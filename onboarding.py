import time
import discord
from aws import RallyBotModel
from shared import shared
from pynamodb.attributes import NumberAttribute

# single-tenant hardcoded ids (see AGENTS.md): intro flow channels + role
RULES_CHANNEL_ID = 1223404781440208977
INTRO_CHANNEL_ID = 1219601598255464528
INTRO_ROLE_ID = 1475608039301054687
# #new: bot-posted welcome channel; visible only to members holding the
# `new` role (granted on join, removed when the rules are accepted)
NEW_CHANNEL_ID = 1219605003111763981
NEW_ROLE_ID = 1572776661957607454
ACCEPT_BUTTON_ID = "rallybot:accept_rules"
WELCOME_EMBED_TITLE = "Welcome to the Chicago Anime Hangouts Discord!"

RULES_MESSAGE = (
	"**Please read the rules above, then click the button below to agree.**\n"
	f"You won't be able to post in <#{INTRO_CHANNEL_ID}> until you do."
)


def _now_ms() -> int:
	return int(time.time() * 1000)


class Intro(RallyBotModel):
	"""Records the single intro post per user (partition 'intro', sort = user snowflake)."""
	message_id = NumberAttribute(null=True)
	timestamp = NumberAttribute(null=True)

	def __init__(self, **kwargs) -> None:
		super().__init__(**kwargs)
		self.id = "intro"


class Welcome(RallyBotModel):
	"""Welcome message in #new (partition 'welcome', sort = user snowflake).

	The row - and the message - survive rules acceptance now: the message
	stays visible to the remaining pending new members. The row's only job
	is letting a rejoining member's fresh join clean up their stale
	welcome from a previous join.
	"""
	message_id = NumberAttribute(null=True)

	def __init__(self, **kwargs) -> None:
		super().__init__(**kwargs)
		self.id = "welcome"


class RulesMessage(RallyBotModel):
	"""The one rules-acceptance button message in #rules (partition 'rules', sort = 0).

	DynamoDB is the source of truth for which message is canonical (same
	pattern as Welcome/Intro): the startup check trusts this pointer first,
	so an unpinned message or a transient pins() failure can never cause a
	repost.
	"""
	message_id = NumberAttribute(null=True)

	def __init__(self, **kwargs) -> None:
		super().__init__(**kwargs)
		self.id = "rules"


RULES_RECORD_SORT = 0


def _get_rules_record() -> RulesMessage | None:
	try:
		return RulesMessage.get("rules", RULES_RECORD_SORT)
	except RulesMessage.DoesNotExist:
		return None
	except Exception as e:
		print(f"ERROR: failed to look up rules message record: {e}")
		return None


def _save_rules_record(message_id: int) -> None:
	try:
		RulesMessage(sort=RULES_RECORD_SORT, message_id=message_id).save()
		print(f"Recorded rules message {message_id} in ddb")
	except Exception as e:
		print(f"ERROR: failed to save rules message record for {message_id}: {e}")


async def _get_intro_role(guild: discord.Guild) -> discord.Role | None:
	role = guild.get_role(INTRO_ROLE_ID)
	if role is None:
		try:
			role = await guild.fetch_role(INTRO_ROLE_ID)
		except Exception as e:
			print(f"ERROR: could not fetch intro role {INTRO_ROLE_ID}: {e}")
			return None
	return role


async def _get_new_role(guild: discord.Guild) -> discord.Role | None:
	role = guild.get_role(NEW_ROLE_ID)
	if role is None:
		try:
			role = await guild.fetch_role(NEW_ROLE_ID)
		except Exception as e:
			print(f"ERROR: could not fetch new-member role {NEW_ROLE_ID}: {e}")
			return None
	return role


async def _grant_new_role(member: discord.Member) -> None:
	"""Give the joiner the `new` role so they can see #new. Best-effort."""
	role = await _get_new_role(member.guild)
	if role is None:
		return
	if role in member.roles:
		return
	try:
		await member.add_roles(role, reason="RallyBot: new member - #new access until rules accepted")
		print(f"Granted new-member role to {member.id}")
	except discord.Forbidden:
		print(f"ERROR: forbidden while adding new-member role to {member.id} - is the bot's role above the new role?")
	except Exception as e:
		print(f"ERROR: failed to add new-member role to {member.id}: {e}")


async def _remove_new_role(member: discord.Member, guild: discord.Guild) -> None:
	"""Take away #new access after rules acceptance. Best-effort, idempotent."""
	role = await _get_new_role(guild)
	if role is None or role not in member.roles:
		return
	try:
		await member.remove_roles(role, reason="RallyBot: accepted the rules; #new access removed")
		print(f"Removed new-member role from {member.id}")
	except discord.Forbidden:
		print(f"ERROR: forbidden while removing new-member role from {member.id} - is the bot's role above the new role?")
	except Exception as e:
		print(f"ERROR: failed to remove new-member role from {member.id}: {e}")


# ordinary user-authored messages; anything else (system notices etc.) is
# never counted as someone's one intro. Discord posts "<user> joined the
# server" notices in a channel with the joining member as the message's
# author, so a bare "is this message in #intro" check is not enough.
USER_MESSAGE_TYPES = (discord.MessageType.default, discord.MessageType.reply)


def _get_intro_record(user_id: int) -> Intro | None:
	"""The user's intro row, or None if they have none (lookup errors count as none)."""
	try:
		return Intro.get("intro", user_id)
	except Intro.DoesNotExist:
		return None
	except Exception as e:
		print(f"ERROR: failed to look up intro record for {user_id}: {e}")
		return None


def _delete_intro_record(user_id: int) -> None:
	"""Best-effort removal of a stale/bogus intro row (logged, non-fatal)."""
	try:
		Intro(sort=user_id).delete()
		print(f"Deleted stale intro record for {user_id}")
	except Exception as e:
		print(f"ERROR: failed to delete stale intro record for {user_id}: {e}")


async def _intro_record_is_live(guild: discord.Guild, record: Intro) -> bool | None:
	"""Is the recorded intro message a real, still-visible user post in #intro?

	True  - the recorded message exists, is an ordinary user post, and its
	        author is the record's user.
	False - the record is stale/bogus: the message was deleted, or it was
	        never a real post (e.g. a join-system notice recorded by an
	        earlier version of the intro guard).
	None  - Discord couldn't be asked right now; callers must treat the
	        record as valid (fail closed) rather than wiping data on a
	        transient error.
	"""
	user_id = record.sort
	try:
		channel = guild.get_channel_or_thread(INTRO_CHANNEL_ID) or await guild.fetch_channel(INTRO_CHANNEL_ID)
	except Exception as e:
		print(f"ERROR: could not resolve intro channel {INTRO_CHANNEL_ID} to verify intro record for {user_id}: {e}")
		return None
	try:
		message = await channel.fetch_message(int(record.message_id))
	except discord.NotFound:
		return False
	except Exception as e:
		print(f"ERROR: failed to fetch recorded intro message {record.message_id} for {user_id}: {e}")
		return None
	if message.type not in USER_MESSAGE_TYPES:
		return False
	if message.author and message.author.id != user_id:
		return False
	return True


async def _notify_author(member: discord.Member, text: str) -> None:
	"""DM the author of a rejected/deleted intro post. Non-fatal on failure."""
	try:
		await member.send(text)
	except discord.Forbidden:
		print(f"WARN: couldn't DM {member.id} (DMs closed)")
	except Exception as e:
		print(f"ERROR: failed to DM {member.id}: {e}")


async def _delete_welcome(user_id: int) -> None:
	"""Delete a member's stale welcome message in #new (cleanup on rejoin).

	Welcome messages are no longer deleted when the rules are accepted, so
	the only caller is on_member_join removing the previous join's welcome
	before posting a fresh one.

	The ddb row is deleted even if the discord-side deletion fails, so a stale
	row can't block future welcomes.
	"""
	try:
		welcome = Welcome.get("welcome", user_id)
	except Welcome.DoesNotExist:
		return
	except Exception as e:
		print(f"ERROR: failed to look up welcome record for {user_id}: {e}")
		return
	try:
		welcome.delete()
	except Exception as e:
		print(f"ERROR: failed to delete welcome record for {user_id}: {e}")
	if not welcome.message_id:
		return
	if shared.quiet:
		print(f"(quiet) would delete welcome message {welcome.message_id} for {user_id}")
		return
	try:
		channel = shared.client.get_channel(NEW_CHANNEL_ID) or await shared.client.fetch_channel(NEW_CHANNEL_ID)
		message = await channel.fetch_message(int(welcome.message_id))
		await message.delete()
	except discord.NotFound:
		pass  # already deleted, nothing to do
	except Exception as e:
		print(f"ERROR: failed to delete welcome message {welcome.message_id} for {user_id}: {e}")


async def handle_accept(interaction: discord.Interaction) -> None:
	"""Grant the intro role when a user clicks the rules-acceptance button."""
	guild = interaction.guild
	member = interaction.user
	if guild is None or not isinstance(member, discord.Member):
		await interaction.response.send_message("This button only works inside the server.", ephemeral=True)
		return
	role = await _get_intro_role(guild)
	if role is None:
		await interaction.response.send_message("Something went wrong (intro role missing) - please contact a moderator.", ephemeral=True)
		return
	if role in member.roles:
		# double click / role already present: make sure #new access is gone
		# (the welcome message stays - other pending members still see it)
		await _remove_new_role(member, guild)
		await interaction.response.send_message(
			f"You've already agreed to the rules - go ahead and post your introduction in <#{INTRO_CHANNEL_ID}>!",
			ephemeral=True,
		)
		return
	record = _get_intro_record(member.id)
	if record is not None:
		# a record exists, but is it real? A stale row whose message was
		# deleted - or a bogus row that actually points at Discord's
		# "<user> joined the server" system notice (its author IS the
		# joining member) - must not lock the user out of #intro forever.
		live = await _intro_record_is_live(guild, record)
		if live is False:
			_delete_intro_record(member.id)
			record = None
		elif live is None:
			# can't verify right now: stay locked rather than wipe data
			print(f"WARN: could not verify intro record for {member.id}; treating as already-posted")
	if record is not None:
		# rejoined member who already used their one intro: no role, no second intro
		await _remove_new_role(member, guild)
		await interaction.response.send_message(
			"Welcome back! You've already posted your introduction, so the intro channel stays locked for you - everything else is open. Enjoy!",
			ephemeral=True,
		)
		return
	try:
		await member.add_roles(role, reason="Accepted the rules")
	except discord.Forbidden:
		print(f"ERROR: forbidden while adding intro role to {member.id} - is the bot's role above the intro role?")
		await interaction.response.send_message("I couldn't assign your intro role - please contact a moderator.", ephemeral=True)
		return
	except Exception as e:
		print(f"ERROR: failed to add intro role to {member.id}: {e}")
		await interaction.response.send_message("Something went wrong - please try again in a moment.", ephemeral=True)
		return
	await interaction.response.send_message(
		f"Thanks for agreeing to the rules! You can now post **one** introduction in <#{INTRO_CHANNEL_ID}> - "
		"the posting permission is removed automatically right after your post. "
		f"You'll also stop seeing <#{NEW_CHANNEL_ID}> now - that's expected.",
		ephemeral=True,
	)
	# rules accepted: #new access goes away (the welcome message stays up for
	# the members who are still onboarding)
	await _remove_new_role(member, guild)


class RulesAcceptView(discord.ui.View):
	"""Persistent view under the rules message; survives restarts via custom_id."""
	def __init__(self):
		super().__init__(timeout=None)

	@discord.ui.button(label="I have read and agree to follow the rules", style=discord.ButtonStyle.success, custom_id=ACCEPT_BUTTON_ID)
	async def accept_button(self, interaction: discord.Interaction, button: discord.ui.Button):
		await handle_accept(interaction)


def _has_accept_button(message: discord.Message) -> bool:
	for row in message.components:
		children = getattr(row, "children", None)
		if children is None:
			continue
		for component in children:
			if getattr(component, "custom_id", None) == ACCEPT_BUTTON_ID:
				return True
	return False


RULES_HISTORY_SCAN_LIMIT = 100


def _is_rules_message(client: discord.Client, message: discord.Message) -> bool:
	"""True if this message is one of the bot's rules-acceptance messages."""
	return message.author.id == client.user.id and _has_accept_button(message)


async def _fetch_message_if_alive(channel: discord.TextChannel, message_id: int) -> discord.Message | None:
	"""Fetch a message by id; None if it was deleted (or can't be retrieved)."""
	try:
		return await channel.fetch_message(message_id)
	except discord.NotFound:
		return None
	except Exception as e:
		print(f"ERROR: failed to fetch rules message {message_id}: {e}")
		return None


async def _scan_rules_messages(client: discord.Client, channel: discord.TextChannel) -> list[discord.Message]:
	"""Find ALL of the bot's rules-acceptance messages (pins + recent history), oldest first."""
	found: dict[int, discord.Message] = {}
	try:
		async for message in channel.pins():
			if _is_rules_message(client, message):
				found[message.id] = message
	except Exception as e:
		print(f"WARN: failed to check pinned messages in rules channel: {e}")
	try:
		async for message in channel.history(limit=RULES_HISTORY_SCAN_LIMIT):
			if _is_rules_message(client, message):
				found[message.id] = message
	except Exception as e:
		print(f"WARN: failed to scan recent history in rules channel: {e}")
	return [found[key] for key in sorted(found)]


async def _delete_duplicate_rules_messages(duplicates: list[discord.Message]) -> None:
	"""Remove extra copies of the rules message left behind by earlier reposts."""
	for dup in duplicates:
		if shared.quiet:
			print(f"(quiet) would delete duplicate rules message {dup.id}")
			continue
		try:
			await dup.delete()
			print(f"Deleted duplicate rules message {dup.id}")
		except discord.NotFound:
			pass  # already gone
		except Exception as e:
			print(f"WARN: failed to delete duplicate rules message {dup.id}: {e}")


async def ensure_rules_message(client: discord.Client, guild: discord.Guild) -> None:
	"""Make sure a rules-acceptance button message exists in #rules (idempotent).

	The ddb pointer (RulesMessage) is the source of truth: if the recorded
	message is still alive we keep it and never repost, even if it was
	unpinned. A missing/dead pointer falls back to scanning pins and recent
	history for a surviving copy, and only then posts fresh. Extra copies
	from earlier reposts are deleted.
	"""
	if shared.quiet:
		print("(quiet) skipping rules-acceptance message check")
		return
	try:
		channel = client.get_channel(RULES_CHANNEL_ID) or await client.fetch_channel(RULES_CHANNEL_ID)
	except Exception as e:
		print(f"ERROR: could not resolve rules channel {RULES_CHANNEL_ID}: {e}")
		return

	canonical: discord.Message | None = None
	record = _get_rules_record()
	if record and record.message_id:
		canonical = await _fetch_message_if_alive(channel, int(record.message_id))
		if canonical is None:
			print(f"Recorded rules message {record.message_id} is gone; looking for a replacement...")

	if canonical is None:
		# recovery: adopt an existing copy before posting a new one
		candidates = await _scan_rules_messages(client, channel)
		if candidates:
			canonical = candidates[0]
			_save_rules_record(canonical.id)
			print(f"Recovered existing rules acceptance message: {canonical.jump_url}")
			await _delete_duplicate_rules_messages(candidates[1:])
		else:
			try:
				canonical = await channel.send(RULES_MESSAGE, view=RulesAcceptView())
			except Exception as e:
				print(f"ERROR: failed to post rules acceptance message: {e}")
				return
			# record the pointer before pinning: a failed pin (e.g. the 50-pin
			# cap) must not make the next startup think the message is missing
			_save_rules_record(canonical.id)
			try:
				await canonical.pin(reason="RallyBot: rules acceptance button")
			except Exception as e:
				print(f"WARN: rules message posted but could not be pinned ({e}): {canonical.jump_url}")
			print(f"Posted rules acceptance message: {canonical.jump_url}")
		return

	# canonical message survived: keep it, re-pin if it lost its pin,
	# and sweep up any duplicate copies from previous reposts
	if not canonical.pinned:
		try:
			await canonical.pin(reason="RallyBot: re-pinning rules acceptance button")
			print(f"Re-pinned rules acceptance message: {canonical.jump_url}")
		except Exception as e:
			print(f"WARN: could not re-pin rules message {canonical.id}: {e}")
	duplicates = [m for m in await _scan_rules_messages(client, channel) if m.id != canonical.id]
	if duplicates:
		print(f"Found {len(duplicates)} duplicate rules message(s); cleaning up...")
		await _delete_duplicate_rules_messages(duplicates)


async def ensure_intro_permissions(client: discord.Client, guild: discord.Guild) -> None:
	"""Lock #intro to the intro role: deny @everyone send, allow the intro role (idempotent)."""
	if shared.quiet:
		print("(quiet) skipping intro channel permission check")
		return
	try:
		channel = client.get_channel(INTRO_CHANNEL_ID) or await client.fetch_channel(INTRO_CHANNEL_ID)
	except Exception as e:
		print(f"ERROR: could not resolve intro channel {INTRO_CHANNEL_ID}: {e}")
		return
	try:
		everyone = channel.overwrites_for(guild.default_role)
		if everyone.send_messages is not False:
			everyone.send_messages = False
			await channel.set_permissions(guild.default_role, overwrite=everyone, reason="RallyBot: intro channel requires rules acceptance")
			print("Locked #intro: denied Send Messages for @everyone.")
	except Exception as e:
		print(f"ERROR: failed to set @everyone overwrite on intro channel: {e}")
	try:
		role = await _get_intro_role(guild)
		if role is None:
			return
		role_overwrite = channel.overwrites_for(role)
		if role_overwrite.send_messages is not True:
			role_overwrite.send_messages = True
			await channel.set_permissions(role, overwrite=role_overwrite, reason="RallyBot: intro role may post in #intro until their first post")
			print("Granted the intro role Send Messages in #intro.")
	except Exception as e:
		print(f"ERROR: failed to set intro role overwrite on intro channel: {e}")


async def on_member_join(member: discord.Member):
	"""Welcome the new member in #intro and remember the message for later cleanup."""
	if member.bot:
		return
	intro_record = _get_intro_record(member.id)
	if intro_record is not None:
		live = await _intro_record_is_live(member.guild, intro_record)
		if live is False:
			# the recorded "intro" was a system-message tombstone or the
			# message has since been deleted: heal and welcome them normally
			_delete_intro_record(member.id)
			print(f"{member} had a stale intro record; cleared it and welcoming normally")
		else:
			# one intro per lifetime: no welcome needed for rejoining members
			# (fail closed when the record can't be verified)
			print(f"{member} rejoined and has already introduced themselves; skipping welcome")
			return
	# remove a stale welcome from a previous join before sending a fresh one
	await _delete_welcome(member.id)
	if shared.quiet:
		print(f"(quiet) would grant the new-member role and send a welcome in #new for {member.id}")
		return
	# the `new` role is what makes #new visible to the joiner; grant it before
	# the welcome is posted so the message doesn't land in a channel they
	# can't see yet
	await _grant_new_role(member)
	embed = discord.Embed(
		title=WELCOME_EMBED_TITLE,
		color=discord.Color.blurple(),
		timestamp=discord.utils.utcnow(),
	)
	embed.add_field(
		name="1 · Read the rules",
		value=f"Head over to <#{RULES_CHANNEL_ID}>, read the rules, then click **\"I have read and agree to follow the rules\"** at the bottom of that channel.",
		inline=False,
	)
	embed.add_field(
		name="2 · Introduce yourself",
		value=f"After agreeing, you can post an introduction in <#{INTRO_CHANNEL_ID}> if you'd like. You get one intro post, so make it count!",
		inline=False,
	)
	embed.add_field(
		name="That's it!",
		value="The rest of the server is open to you right away. Have fun!",
		inline=False,
	)
	embed.set_footer(text="This channel will disappear from your sidebar once you accept the rules.")
	try:
		channel = member.guild.get_channel(NEW_CHANNEL_ID) or await shared.client.fetch_channel(NEW_CHANNEL_ID)
	except Exception as e:
		print(f"ERROR: could not resolve new channel {NEW_CHANNEL_ID} for welcome: {e}")
		return
	try:
		welcome_message = await channel.send(
			content=f"Welcome to the server, <@{member.id}>! 👋",
			embed=embed,
		)
	except discord.Forbidden:
		print(f"WARN: no permission to send welcome message in #new for {member.id}")
		return
	except Exception as e:
		print(f"ERROR: failed to send welcome message for {member.id}: {e}")
		return
	# discord-side send succeeded; now persist the pointer so the message can be
	# auto-deleted when they accept the rules (failure here is logged, not fatal)
	try:
		Welcome(sort=member.id, message_id=welcome_message.id).save()
	except Exception as e:
		print(f"ERROR: failed to save welcome record for {member.id}: {e}")
	print(f"Sent welcome message for {member.id} -> {welcome_message.id}")


async def handle_intro_message(message: discord.Message):
	"""Enforce the one-intro-post rule in #intro.

	The channel permission overwrite (intro role allowed, @everyone denied) is
	the primary gate; this guard backs it up and removes the role after the
	user's single intro post.
	"""
	if message.author.bot:
		return
	# only ordinary user posts can consume the one intro. Discord's
	# "<user> joined the server" system notices are MESSAGE_CREATE events
	# whose author is the joining member - without this check they were
	# recorded as the user's one intro the instant they joined, locking
	# them out of #intro before they ever typed a word.
	if message.type not in USER_MESSAGE_TYPES:
		return
	if not isinstance(message.author, discord.Member):
		return
	if message.guild is None:
		return
	# staff bypass: admins and moderators manage the space, they don't get
	# their messages deleted
	perms = message.author.guild_permissions
	if perms.administrator or perms.manage_messages or perms.moderate_members:
		return

	intro_record = _get_intro_record(message.author.id)
	if intro_record is not None:
		live = await _intro_record_is_live(message.guild, intro_record)
		if live is False:
			# stale/bogus row (message deleted, or a system-notice tombstone):
			# heal it and let this genuine post count as their one intro
			_delete_intro_record(message.author.id)
			print(f"Healed stale intro record for {message.author.id}; allowing this post")
		else:
			# they already used their one intro: delete the repeat and explain
			# (fail closed if the record can't be verified right now)
			try:
				await message.delete()
			except discord.NotFound:
				pass
			except Exception as e:
				print(f"ERROR: failed to delete repeat intro message {message.id} from {message.author.id}: {e}")
			await _notify_author(message.author, "You've already posted your introduction in the intro channel - only one intro per person, so this one was removed. If you'd like to share an update, feel free to post elsewhere in the server!")
			return

	# first (valid) intro: record it, then remove the intro role
	try:
		Intro(sort=message.author.id, message_id=message.id, timestamp=_now_ms()).save()
	except Exception as e:
		print(f"ERROR: failed to save intro record for {message.author.id}: {e}")
		# don't strip the role if we couldn't record the post - otherwise the
		# user could end up unable to post at all
		return

	guild = message.guild
	if guild:
		role = await _get_intro_role(message.guild)
		if role is not None and role in message.author.roles:
			try:
				await message.author.remove_roles(role, reason="Posted their intro; one-intro rule")
				print(f"Removed intro role from {message.author.id} after their intro post")
			except discord.Forbidden:
				print(f"ERROR: forbidden while removing intro role from {message.author.id} - is the bot's role above the intro role?")
			except Exception as e:
				print(f"ERROR: failed to remove intro role from {message.author.id}: {e}")
	print(f"Recorded intro post {message.id} from {message.author.id}; intro role removed.")


async def ensure_new_permissions(client: discord.Client, guild: discord.Guild) -> None:
	"""Gate #new to the `new` role: deny @everyone view, allow the role (idempotent).

	New joiners get the role in on_member_join; accepting the rules removes
	it, which takes away their read access to #new. The role is also denied
	Send Messages so #new stays a bot-posted welcome channel.
	"""
	if shared.quiet:
		print("(quiet) skipping new channel permission check")
		return
	try:
		channel = client.get_channel(NEW_CHANNEL_ID) or await client.fetch_channel(NEW_CHANNEL_ID)
	except Exception as e:
		print(f"ERROR: could not resolve new channel {NEW_CHANNEL_ID}: {e}")
		return
	try:
		everyone = channel.overwrites_for(guild.default_role)
		if everyone.view_channel is not False:
			everyone.view_channel = False
			await channel.set_permissions(guild.default_role, overwrite=everyone, reason="RallyBot: #new is for pending new members only")
			print("Locked #new: denied View Channel for @everyone.")
	except Exception as e:
		print(f"ERROR: failed to set @everyone overwrite on new channel: {e}")
	try:
		role = await _get_new_role(guild)
		if role is None:
			return
		role_overwrite = channel.overwrites_for(role)
		changed = False
		if role_overwrite.view_channel is not True:
			role_overwrite.view_channel = True
			changed = True
		if role_overwrite.send_messages is not False:
			role_overwrite.send_messages = False
			changed = True
		if changed:
			await channel.set_permissions(role, overwrite=role_overwrite, reason="RallyBot: pending new members may read #new (send denied)")
			print("Granted the new-member role View Channel in #new (Send Messages denied).")
	except Exception as e:
		print(f"ERROR: failed to set new-member role overwrite on new channel: {e}")


async def wipe_intro_welcomes(client: discord.Client, guild: discord.Guild) -> list[int]:
	"""Delete every bot-sent welcome message left in #intro (runs each startup).

	Welcome messages used to be posted in #intro; they now go to #new. This
	sweeps #intro's history and removes any surviving bot-authored welcome
	embeds, matched by author + embed title so nothing else in the channel
	is touched. After the first run it is a cheap no-op scan. Returns the
	ids of the messages it deleted (empty in quiet mode).
	"""
	me = client.user
	if me is None:
		print("WARN: wipe_intro_welcomes ran before the client was ready; skipping")
		return []
	try:
		channel = client.get_channel(INTRO_CHANNEL_ID) or await client.fetch_channel(INTRO_CHANNEL_ID)
	except Exception as e:
		print(f"ERROR: could not resolve intro channel {INTRO_CHANNEL_ID} for the welcome wipe: {e}")
		return []
	stale: list[discord.Message] = []
	try:
		async for message in channel.history(limit=None):
			if message.author.id != me.id:
				continue
			if any(getattr(e, "title", None) == WELCOME_EMBED_TITLE for e in message.embeds):
				stale.append(message)
	except Exception as e:
		print(f"ERROR: failed to sweep #intro history for old welcome messages: {e}")
		return []
	deleted: list[int] = []
	for message in stale:
		if shared.quiet:
			print(f"(quiet) would delete old welcome message {message.id} in #intro")
			continue
		try:
			await message.delete()
			deleted.append(message.id)
			print(f"Deleted old welcome message {message.id} in #intro")
		except discord.NotFound:
			pass  # already gone
		except Exception as e:
			print(f"WARN: failed to delete old welcome message {message.id}: {e}")
	if deleted:
		print(f"Wiped {len(deleted)} old welcome message(s) from #intro")
	return deleted


def setup(client: discord.Client, guild: discord.Guild) -> None:
	"""Register persistent UI listeners for the onboarding flow."""
	# persistent view: discord.py replays button clicks after restarts because
	# the custom_id is registered on the client
	client.add_view(RulesAcceptView())


async def startup_checks(client: discord.Client, guild: discord.Guild) -> None:
	"""Idempotent onboarding maintenance run once at startup."""
	await ensure_rules_message(client, guild)
	await ensure_intro_permissions(client, guild)
	await ensure_new_permissions(client, guild)
	await wipe_intro_welcomes(client, guild)
