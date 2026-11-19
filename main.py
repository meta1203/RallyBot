import discord
from discord import app_commands

from shared import shared
import adhoc
import events
import forum
import report
import onboarding
import selfroles

from apscheduler.triggers.cron import CronTrigger
import asyncio
import os
import datetime
from traceback import format_exc as get_stacktrace
from pynamodb.exceptions import AttributeDeserializationError

intents = discord.Intents.default()
# required intents for the bot to function
intents.guild_scheduled_events = True
intents.guild_messages = True
# member events (join) power the onboarding welcome + intro flow
intents.members = True

client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)

async def set_globals():
	shared.client = client
	shared.guild = await client.fetch_guild("1219601473948614737")

async def update_events():
	# the meetup fetch/scrape is blocking requests; run it in a worker thread
	# so it doesn't stall the discord event loop (and its heartbeats)
	on_meetup = await asyncio.to_thread(events.fetch_meetup_events)
	for event in on_meetup:
		discord_event: (discord.ScheduledEvent | None) = None
		if event.snowflake_id:
			discord_event = None
			try:
				discord_event = await shared.guild.fetch_scheduled_event(event.snowflake_id)
			except discord.errors.NotFound as e:
				print(f"Invalid snowflake value for {event.title}, this has likely been deleted from discord, recreating...")
			except Exception as e:
				print(f"Exception occured while processing {event.title} ({event.id} | {event.snowflake_id}):\n{get_stacktrace()}")
				continue
		if discord_event:
			# check if the event needs updating
			updates = {}
			if discord_event.name != event.title:
				print(f"{discord_event.name} -> {event.title}")
				updates['name'] = event.title
			if discord_event.description != event.description:
				print(f"{discord_event.description} -> {event.description}")
				updates['description'] = event.description
			if discord_event.start_time != event.start_time:
				print(f"{discord_event.start_time} -> {event.start_time}")
				updates['start_time'] = event.start_time
			# use the explicit endtime if it exists and is set, otherwise its implicitly an hour long
			if hasattr(event, 'endtime') and event.endtime and discord_event.end_time != event.endtime:
				updates['end_time'] = event.endtime
				if discord_event.start_time > event.endtime:
					# the new end time is before the start time discord has on record,
					# which discord rejects ("Cannot schedule event to end before
					# starting."), so push the start time (meetup's, which precedes
					# the new end) in the same edit to keep the update valid
					print(f"{event.title}: new end time {event.endtime} is before the stored start time {discord_event.start_time}, updating start time as well")
					updates['start_time'] = event.start_time
			if discord_event.location != event.location:
				print(f"{discord_event.location} -> {event.location}")
				updates['location'] = event.location
			if len(updates) > 0:
				try:
					await discord_event.edit(**updates)
					event.save()
				except Exception as e:
					print(f"Exception occured while updating \n{event} \n{discord_event}\n<- {updates} :\n{get_stacktrace()}")
					continue
				category = get_channel_for_ddb_event(event)
				# keep the category channel in sync silently and update the
				# event's forum post instead of pinging the role
				await forum.update_forum_post(event)
				print(f"Updated discord event {event.sort} | {event.title}")
			else:
				print(f"{event.title} already exists.")
				# daily catch-up: events first announced more than a month out
				# only get their forum post once they start in less than a
				# month (see forum.event_in_post_window / ensure_forum_post)
				await forum.ensure_forum_post(event)
		else:
			# has not been created, so create it
			discord_event = await shared.guild.create_scheduled_event(
				name=event.title,
				description=event.description,
				start_time=event.start_time,
				end_time=event.endtime if hasattr(event, 'endtime') and event.endtime else (event.start_time + datetime.timedelta(hours=1)),
				location=event.location,
				entity_type=discord.EntityType.external,
				privacy_level=discord.PrivacyLevel.guild_only
			)
			event.snowflake_id = discord_event.id
			event.save()
			print(f"Created new event w/ snowflake id: {event.snowflake_id}")
			await notify_new_event(event)
	# check for cancelled events and remove them from ddb
	hashed_ids: set[int] = set(map(lambda event: event.sort, on_meetup))
	for event in events.MeetupEvent.scan(index_name="timestamp-index", filter_condition=events.MeetupEvent.timestamp > int(datetime.datetime.now(shared.central_time).timestamp() * 1000)):
		if event.sort not in hashed_ids:
			if (event.source or "meetup") == "forum":
				# ad hoc event (extracted from a forum post): nothing to
				# recheck against meetup — the record is forum-managed
				continue
			print(f"rechecking event {event.sort} | {event.title} ...")
			# only catch up the forum post when the recheck confirms the event
			# is still live on meetup (a False means deleted or skipped —
			# re-posting then would resurrect a cancelled event's post)
			still_live = await events.check_existing_event(event)
			if still_live:
				await forum.ensure_forum_post(event)

def get_channel_for_ddb_event(event: events.MeetupEvent):
	if not event:
		return 'events-general'
	category = event.category
	if category not in events.categories:
		category = 'other'
	if category == 'other':
		category = 'events-general'
	return category

async def notify_new_event(event: events.MeetupEvent):
	# post the event to the event-chat forum (tagged + linked)
	await forum.create_forum_post(event)

async def adopt_scheduled_events():
	"""Hourly sweep: discord scheduled events that aren't tracked in ddb
	(created manually in the discord ui or by another bot) are adopted into
	tracking and get a forum post like any tracked event. Reminder pings
	("is tomorrow!" / "starts soon!") were removed on purpose: event
	reminders are implicit from the website, forum posts, meetup, and the
	weekly digest."""
	discord_events = await shared.guild.fetch_scheduled_events()
	for de in discord_events:
		query = events.MeetupEvent.scan(index_name="snowflake_id-index", filter_condition=events.MeetupEvent.snowflake_id == de.id)
		# ResultIterator.next() raises StopIteration when nothing matches (e.g.
		# discord events that were created manually), which used to kill the
		# entire notification run, so use a non-throwing next() instead
		try:
			ddb_event: events.MeetupEvent | None = next(iter(query), None)
		except (AttributeDeserializationError, ValueError):
			# a single malformed row must not kill the run; log loudly and
			# treat the event as untracked-malformed (skip, don't adopt —
			# adopting would overwrite the row we can't even read)
			print(f"ERROR: ddb row for discord event {de.id} failed to deserialize:\n{get_stacktrace()}")
			continue
		if ddb_event is None:
			# not tracked in ddb: adopt it so it shows up on the site
			if de.status == discord.EventStatus.scheduled:
				# from_discord_event hits the AI categorizer + dynamodb; keep it off the event loop
				ddb_event = await asyncio.to_thread(events.MeetupEvent.from_discord_event, de)
				await notify_new_event(ddb_event)

@client.event
async def on_member_join(member: discord.Member):
	# new-user onboarding: welcome in #new + rules-acceptance flow
	try:
		await onboarding.on_member_join(member)
	except Exception as e:
		print(f"ERROR: onboarding welcome failed for {member}:\n{get_stacktrace()}")

@client.event
async def on_message(message: discord.Message):
	# enforce the one-intro-post rule in #intro (permission overwrite is the
	# primary gate; this catches role re-grants and races)
	if message.channel.id == onboarding.INTRO_CHANNEL_ID:
		await onboarding.handle_intro_message(message)

@client.event
async def on_thread_create(thread: discord.Thread):
	# ad hoc events: user-created event posts in #event-chat are analyzed
	# and (when they carry enough info) mirrored into ddb for cah.moe
	try:
		await adhoc.process_thread(thread)
	except Exception as e:
		print(f"ERROR: ad hoc event processing failed for thread {thread.id}:\n{get_stacktrace()}")

@client.event
async def on_raw_thread_update(payload: discord.RawThreadUpdateEvent):
	# catches tag add/remove (nonpublic), archive/unarchive and name edits.
	# Always REST-fetch the thread: the library dispatches raw_thread_update
	# BEFORE updating the cache, so a cached thread here still carries the
	# pre-update applied_tags and a stale read silently skips tag handling.
	if payload.parent_id != forum.FORUM_CHANNEL_ID:
		return
	try:
		thread = await shared.guild.fetch_channel(payload.thread_id)
		if isinstance(thread, discord.Thread):
			await adhoc.process_thread(thread)
	except discord.errors.NotFound:
		pass  # thread deleted before we could look at it; on_raw_thread_delete handles it
	except Exception as e:
		print(f"ERROR: ad hoc event update failed for thread {payload.thread_id}:\n{get_stacktrace()}")

@client.event
async def on_raw_message_edit(payload: discord.RawMessageUpdateEvent):
	# a forum post's starter message id == its thread id: that equality
	# identifies a post-body edit (replies inside the thread are ignored —
	# only the post body is analyzed). Uncached threads are skipped; the
	# startup sweep picks up any missed edits.
	if payload.message_id != payload.channel_id or not payload.guild_id:
		return
	try:
		thread = await shared.guild.fetch_channel(payload.channel_id)
		if isinstance(thread, discord.Thread) and thread.parent_id == forum.FORUM_CHANNEL_ID:
			await adhoc.process_thread(thread)
	except Exception as e:
		print(f"ERROR: ad hoc event reanalysis failed for thread {payload.channel_id}:\n{get_stacktrace()}")

@client.event
async def on_raw_thread_delete(payload: discord.RawThreadDeleteEvent):
	# deleted forum post -> drop the tracking row + its event record. Called
	# unconditionally: cleanup_deleted_post is gated on the ForumEvent row's
	# existence, so non-event-chat deletions are a cheap no-op.
	try:
		await adhoc.cleanup_deleted_post(payload.thread_id)
	except Exception as e:
		print(f"ERROR: ad hoc event cleanup failed for thread {payload.thread_id}:\n{get_stacktrace()}")

@client.event
async def on_ready():
	await set_globals()
	print(f'We have logged in as {client.user}')

	# Register and sync the report context menu command (guild-scoped for instant availability)
	report.setup(tree, shared.guild)
	# self-assignable roles: /roles picker + /selfrole admin whitelist
	selfroles.setup(tree, shared.guild)
	await tree.sync(guild=shared.guild)

	# set up the onboarding flow: persistent rules button + #intro/#new permission locks
	onboarding.setup(client, shared.guild)
	await onboarding.startup_checks(client, shared.guild)

	# Run update_events once at startup
	await update_events()

	# Schedule update_events to run daily at 12:30 PM
	shared.scheduler.add_job(update_events, CronTrigger(hour=12, minute=30, timezone="America/Chicago"), max_instances=1)
	# fill recurring ad hoc series' calendars through the 30-day horizon
	# (pure date math; runs right after the meetup sync)
	shared.scheduler.add_job(adhoc.materialize_future_occurrences, CronTrigger(hour=12, minute=45, timezone="America/Chicago"), max_instances=1)
	# adopt untracked discord scheduled events (created manually in the ui)
	# into tracking; runs hourly on the hour. Reminder pings were removed —
	# they live implicitly in the site/forum/meetup/weekly digest now.
	shared.scheduler.add_job(adopt_scheduled_events, CronTrigger(minute=0), max_instances=1)
	# weekly announcements digest, sundays 3pm central. misfire_grace_time +
	# coalesce cover a restart landing within an hour of the slot (fire once,
	# late); longer outages stay silent — the ddb send ledger in forum.py
	# records the gap for /rally admin reannounce, nothing auto-sends
	shared.scheduler.add_job(forum.send_weekly_announcements, CronTrigger(day_of_week='sun', hour=15, minute=0, timezone="America/Chicago"), max_instances=1,
		misfire_grace_time=3600, coalesce=True)
	# create/refresh forum posts for upcoming events (also repairs posts
	# written before full_description existed)
	try:
		await forum.sync_forum_posts()
	except Exception as e:
		print(f"forum post sync failed:\n{get_stacktrace()}")
	# ad hoc forum events: ensure the nonpublic tag, backfill/analyze all
	# forum posts (hash-guarded), reconcile rows for offline deletions
	try:
		await adhoc.startup_sweep()
	except Exception as e:
		print(f"ad hoc event sweep failed:\n{get_stacktrace()}")
	# visibility only (logs, never sends): flag a weekly digest slot with no
	# send record, e.g. the bot was offline sunday 3pm; recovery is manual
	# via /rally admin reannounce
	try:
		await forum.check_missed_digest()
	except Exception as e:
		print(f"digest ledger check failed:\n{get_stacktrace()}")
	shared.scheduler.start()
	print("Successfully scheduled jobs.")

client.run(os.getenv('DISCORD_TOKEN'))
