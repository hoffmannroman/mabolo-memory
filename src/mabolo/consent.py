"""What a person actually typed, kept long enough to check a quote against.

The write tools take a `quote`: the sentence that authorised the change. The
model supplies it, so on its own it proves nothing, and a gate that trusts it
is a gate made of paper. This module is the other half. The prompt hook writes
down every prompt it is handed, the server reads those notes back, and only a
quote that appears verbatim in one of them produces `verified.by: human:<id>`.

Four things that are not obvious:

* **It lives outside the vault.** The vault is the only source of knowledge and
  everything here is disposable, so the notes go under `XDG_STATE_HOME`. A
  prompt is also not something anybody asked to keep, which is why they expire
  on their own.
* **A quote is matched against a message, not against a session.** The server
  is started by the client without ever being told which session it belongs to,
  so it cannot honestly claim "this sentence, in this conversation". What it
  can show is "this sentence, typed in this directory, within the window", and
  that is exactly what it says. A client that sets `MABOLO_SESSION_ID` gets the
  stronger reading for free.
* **Capitalisation does not decide.** A model relaying a sentence may start it
  with a capital where the person did not, and refusing over that teaches
  callers to pad the quote until something matches. The words have to be the
  person's; the shift key does not.
* **A short quote is not a quote.** "yes" appears in half of all prompts. Below
  the floor there is nothing to recognise, so there is nothing to verify.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .git import redact as redact_credentials

#: Where the notes live, one file per session.
STATE_DIRNAME = "mabolo"
PROMPTS_DIRNAME = "prompts"

#: How long a note is any use. A quote is checked against what somebody typed
#: in the same sitting; a week later the sentence may still be on disk, and the
#: person who typed it is long gone.
RETENTION_DAYS = 7

#: How far back the search for a quote looks when the client did not say which
#: session this is. Long enough for a day's work, short enough that yesterday's
#: sentence cannot authorise today's write.
WINDOW_HOURS = 12

#: Only for explaining a refusal, never for verifying one. See `_why_not`.
_FOREVER_HOURS = 24 * 365 * 100

#: The shortest quote that can be recognised at all. Twelve is roughly three
#: ordinary words: below that a sentence is not a sentence, and "yes", "do it"
#: and "that one" all appear in half of every day's prompts, so a floor under
#: them is what keeps a word from authorising a write. The one caller allowed
#: below it, answering a proposal by its id, replaces the length with a shape.
MIN_QUOTE_CHARS = 12

#: The longest prompt kept whole. A quote out of a longer one cannot be
#: verified, which is the honest outcome: what was not kept cannot be shown.
MAX_PROMPT_CHARS = 8000

#: When a session's file grows past this it is rewritten with its newest lines.
#: A long session should not turn into an unbounded file nobody reads.
MAX_LINES = 500

#: The environment variable a client may set so that a session can be named.
ENV_SESSION = "MABOLO_SESSION_ID"

#: Where else to look for the name of this conversation, in order.
#:
#: Claude Code does not set MABOLO_SESSION_ID, but it does put its own session
#: id into the environment of every MCP server it starts — the same session
#: whose prompts the hook is writing, under the same name. Reading it makes the
#: check *narrower*, not looser: only this conversation's sentences count,
#: instead of any session that shared a directory inside the window. It also
#: stops a plain `cd` from invalidating a sentence the person really typed,
#: which is what a coding agent does all day.
#:
#: Found on 2026-09-22, after three refusals in a row for sentences that were
#: in the notes the whole time. The agent had moved into a subdirectory between
#: the first write and the second.
ENV_SESSION_FALLBACKS = ("CLAUDE_CODE_SESSION_ID",)

#: A session id becomes a file name, and a file system that does not tell
#: `abc` from `ABC` would then let one session's sentences authorise another's
#: writes. Folding the case here costs nothing and closes that.
_SAFE_ID = re.compile(r"[^a-z0-9._-]+")
_SPACE = re.compile(r"\s+")

#: The wrapper a client puts around a message that came from another agent
#: rather than from the person. It is added by the client, not by whoever sent
#: the message, so it cannot be spelled away by the sender.
#:
#: A relayed message reaches the prompt hook the same way a typed sentence
#: does, and until this was here it was written down the same way: in one real
#: session four of ten notes were another agent's, eleven thousand characters
#: of text that any quote could then be taken from, and the commit would have
#: said the person had approved it. That is the exact claim this whole module
#: exists to be able to make honestly.
#:
#: Matched anywhere in the text and not only at the front. A prompt that
#: carries this is at best partly somebody else's, and the failure that costs
#: least is the one where a quote cannot be verified: the write is refused and
#: the model has to go and ask.
_RELAYED = re.compile(r"<cross-session-message\b", re.IGNORECASE)

#: Assignments that carry a secret. A prompt is the one place where a person
#: pastes one by accident, and this file outlives the sentence they pasted it
#: into. A redacted secret can no longer authorise a write that quotes it,
#: which is the right trade in both directions.
_SECRET = re.compile(
    r"""(?ix)
    \b(
        (?:api[_-]?key|secret|token|password|passwd|pwd|authorization|bearer)
        \s*[:=]?\s*
    )
    (\S{8,})
    """
)


@dataclass(frozen=True)
class Prompt:
    """One thing a person typed, as it was written down."""

    at: dt.datetime
    cwd: str
    text: str
    session: str
    #: The processes the hook ran under, nearest first, as `lineage` names
    #: them. Empty for notes written before this was kept, and on a system
    #: that does not say.
    client: tuple[str, ...] = ()


@dataclass(frozen=True)
class Consent:
    """The evidence behind one write, or the reason there is none."""

    quote: str
    verified: bool
    at: dt.datetime | None = None
    session: str | None = None
    reason: str = ""

    def source_note(self) -> str:
        """One line naming where the sentence was seen, for a commit message."""
        if not self.verified or self.at is None:
            return "unverified quote"
        return f"quoted from a prompt at {self.at.isoformat(timespec='seconds')}"


def state_home() -> Path:
    override = os.environ.get("XDG_STATE_HOME")
    return Path(override) if override else Path.home() / ".local" / "state"


def prompt_dir() -> Path:
    return state_home() / STATE_DIRNAME / PROMPTS_DIRNAME


def session_id(value: object = None) -> str:
    """A file name for a session, from whatever the client called it.

    The readable part is what a person sees in the directory; the eight
    characters after it are what make it a name. Folding alone collided in
    three ways at once: `team/a` and `team?a` both became `team-a`, two ids
    differing past the sixty-fourth character were cut to the same stem, and
    everything unprintable became `unnamed`. Two sessions sharing one file
    means one session's sentences authorise the other's writes, which is the
    one thing this whole directory exists to prevent.
    """
    raw = value if isinstance(value, str) and value.strip() else os.environ.get(ENV_SESSION, "")
    text = str(raw).strip()
    if not text:
        return "unnamed"
    cleaned = _SAFE_ID.sub("-", text.lower())[:40].strip("-") or "session"
    return f"{cleaned}-{hashlib.sha256(text.encode('utf-8')).hexdigest()[:8]}"


def redact(text: str) -> str:
    """A prompt with the obvious secrets taken out of it."""
    return _SECRET.sub(lambda m: m.group(1) + "***", redact_credentials(text))


def normalise(text: str) -> str:
    """One line of whitespace, for comparing a quote with a prompt."""
    return _SPACE.sub(" ", text).strip()


def relayed(text: str) -> bool:
    """Whether this arrived from another agent rather than from the person.

    The client wraps such a message before the hook ever sees it, so the tag is
    evidence about where the text came from and not something its sender chose
    to include.
    """
    return bool(isinstance(text, str) and _RELAYED.search(text))


#: How many processes up `lineage` looks. A client runs a hook through a shell
#: or directly, so the client itself is the parent or the grandparent; one more
#: level is room for a wrapper, and anything further up is shared by unrelated
#: sessions (a terminal, an editor) and must not be reached.
LINEAGE_DEPTH = 3


def _process(pid: int) -> tuple[str, int] | None:
    """One process as a name that outlives a reused pid, and its parent.

    The start time goes into the name, read from `/proc`: a pid alone is
    handed out again, and a note naming a process that is long gone must not
    match the stranger that got its number. Where `/proc` is missing there is
    no such name, and nothing is matched by process at all.
    """
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    # The command name sits in parentheses and may itself hold spaces and
    # parentheses, so the fields are counted from the last closing one.
    fields = raw[raw.rfind(")") + 2:].split()
    try:
        return f"{pid}@{fields[19]}", int(fields[1])
    except (IndexError, ValueError):
        return None


def lineage(depth: int = LINEAGE_DEPTH) -> tuple[str, ...]:
    """The processes above this one, nearest first, at most `depth` of them.

    Written into every note by the prompt hook. The MCP server is started by the
    same client process the hook is, so the client's name in a note is what lets
    the server tell its own conversations from a parallel one in the same
    directory, including the ones the client began after the server started.
    """
    out: list[str] = []
    pid = os.getppid()
    for _ in range(depth):
        if pid <= 1:
            break
        found = _process(pid)
        if found is None:
            break
        name, pid = found
        out.append(name)
    return tuple(out)


def client() -> str:
    """The process that started this one, as `lineage` names it, or nothing."""
    found = lineage(1)
    return found[0] if found else ""


def record(text: str, *, cwd: str | Path | None = None, session: object = None,
           at: dt.datetime | None = None, directory: Path | None = None,
           client: tuple[str, ...] = ()) -> Path | None:
    """Write one prompt down, and never fail the caller over it.

    The prompt hook runs ahead of the person's own sentence and promises not to
    get in the way, so every failure here is swallowed. A note that could not
    be written means a quote that cannot be verified later, which is a refused
    write rather than a lost one.

    A message relayed from another agent is not written down at all. It reaches
    this hook exactly as a typed sentence does, and a note is only ever read
    back to answer one question: did the person say this. Another agent's
    sentence is not an answer to that question, whatever it says and however
    plainly it reports what the person told *it*. A session cannot manufacture
    consent for another one, and this is where that stops being a sentence in a
    document.
    """
    if not isinstance(text, str) or not text.strip():
        return None
    if relayed(text):
        return None
    where = Path(directory) if directory else prompt_dir()
    name = session_id(session)
    target = where / f"{name}.jsonl"
    moment = at or dt.datetime.now().astimezone()
    note: dict[str, object] = {
        "at": moment.isoformat(timespec="seconds"),
        "cwd": str(cwd or ""),
        "text": redact(text)[:MAX_PROMPT_CHARS],
    }
    if client:
        note["client"] = list(client)
    line = json.dumps(note, ensure_ascii=False)
    try:
        where.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        trim(target)
        forget_old(where, now=moment)
    except OSError:
        return None
    return target


def trim(target: Path, limit: int = MAX_LINES) -> None:
    """Keep the newest lines of one session's file and drop the rest.

    Public, because the other disposable notes have the same cap for the same
    reason and a second copy of two lines is still a second place to change.
    """
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return
    if len(lines) <= limit:
        return
    target.write_text("\n".join(lines[-limit:]) + "\n", encoding="utf-8")


def forget_old(directory: Path | None = None, *, now: dt.datetime | None = None,
               days: int = RETENTION_DAYS) -> int:
    """Delete session files nothing can be verified against any more."""
    where = Path(directory) if directory else prompt_dir()
    moment = now or dt.datetime.now().astimezone()
    cutoff = moment - dt.timedelta(days=days)
    gone = 0
    try:
        files = sorted(where.glob("*.jsonl"))
    except OSError:
        return 0
    for path in files:
        try:
            touched = dt.datetime.fromtimestamp(path.stat().st_mtime).astimezone()
            if touched < cutoff:
                path.unlink()
                gone += 1
        except OSError:
            continue
    return gone


def _same_place(one: str | Path, other: str | Path) -> bool:
    """Whether two paths are the same directory, asked of the file system.

    Comparing the resolved text is wrong on a file system that does not
    distinguish case: the same folder written two ways becomes two places, and
    a sentence the person really typed stops authorising anything. `samefile`
    asks about inodes, which is the question actually being asked. It needs
    both to exist, so the text comparison stays as the fallback.
    """
    try:
        return os.path.samefile(one, other)
    except OSError:
        try:
            return str(Path(one).resolve()) == str(Path(other).resolve())
        except OSError:
            return False


def _within(typed_in: str | Path, here: str | Path) -> bool:
    """Whether a prompt was typed in this directory or in a folder below it.

    The server stands where the client was started, and the hook records where
    the session is when the person types, which after a `cd backend` is one
    level down. Both are the same piece of work: a sentence typed in a subfolder
    of a project authorises a write from the project, never the other way round
    and never from a sibling.
    """
    if _same_place(typed_in, here):
        return True
    try:
        return Path(typed_in).resolve().is_relative_to(Path(here).resolve())
    except (OSError, ValueError):
        return False


def _read(path: Path) -> list[Prompt]:
    session = path.stem
    out: list[Prompt] = []
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return out
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        try:
            at = dt.datetime.fromisoformat(str(data.get("at", "")))
        except ValueError:
            continue
        if at.tzinfo is None:
            at = at.astimezone()
        text = data.get("text")
        if not isinstance(text, str):
            continue
        lineage_seen = data.get("client")
        names = tuple(str(n) for n in lineage_seen) if isinstance(lineage_seen, list) else ()
        out.append(Prompt(at=at, cwd=str(data.get("cwd") or ""), text=text, session=session,
                          client=names))
    return out


def _session_from_host() -> str:
    """The session this process belongs to, according to whoever started it."""
    for name in ENV_SESSION_FALLBACKS:
        found = os.environ.get(name, "").strip()
        if found:
            return found
    return ""


def seen_prompts(*, cwd: str | Path | None = None, session: object = None, now: dt.datetime | None = None,
         window_hours: int = WINDOW_HOURS, directory: Path | None = None,
         client: str = "") -> list[Prompt]:
    """The prompts a quote may be checked against, newest first.

    With a session named, only that session's notes count and the window does
    not apply: the client has said which conversation this is, and that is the
    stronger claim. Without one, the notes are those written in this directory
    inside the window.

    **The client process names this conversation's sessions too.** A name read
    off the host goes stale: Claude Code starts a new session on `/clear`, on
    `--continue` and after a compaction, while the server it started keeps the
    id it was born with. Every sentence typed after that was written under the
    new id and checked against the old one, and every write was refused for a
    sentence that was on disk the whole time: six reports from three machines.
    So `client`, the process that started this server, counts as a name as
    well. The hook writes the processes it ran under into every note, and a
    session whose notes carry this client is one of this client's
    conversations, whichever id it goes by now. A parallel session in the same
    directory is another client process and stays out.
    """
    where = Path(directory) if directory else prompt_dir()
    moment = now or dt.datetime.now().astimezone()
    asked = session if isinstance(session, str) else ""
    claimed = asked.strip() or os.environ.get(ENV_SESSION, "").strip()
    guessed = "" if claimed else _session_from_host()
    named = claimed or guessed
    try:
        files = sorted(where.glob("*.jsonl"))
    except OSError:
        return []
    notes = {path: _read(path) for path in files}
    own: set[str] = {session_id(named)} if named else set()
    if client and not claimed:
        own |= {path.stem for path, read in notes.items() if any(client in p.client for p in read)}
    mine = [path for path in files if path.stem in own]
    # A name the caller gave is a claim, and an empty result is the right
    # answer to it: that is how one session's notes stay out of another's. A
    # name merely read off the host or the process is a guess, and a guess with
    # no notes behind it must not lock the person out of their own memory: fall
    # back to the window and the directory, which is where we were before.
    trusted = bool(mine) or bool(claimed)
    if trusted:
        files = mine
    prompts: list[Prompt] = []
    here = str(Path(cwd).resolve()) if cwd else ""
    cutoff = moment - dt.timedelta(hours=window_hours)
    for path in files:
        for prompt in notes[path]:
            if not trusted:
                if prompt.at < cutoff:
                    continue
                if here and prompt.cwd and not _within(prompt.cwd, here):
                    continue
            prompts.append(prompt)
    return sorted(prompts, key=lambda p: p.at, reverse=True)


#: The two words that answer a proposal. Only these two: every softer word
#: ("ok", "fine", "not that one") is a word a model can find somewhere in a
#: sentence and call an answer.
VERDICTS = ("yes", "no")

#: The words that give a verdict, and the verdict each one gives. The same two
#: answers in the two languages this memory is written in, not softer ones:
#: "ja" and "nein" are as unmistakable as "yes" and "no", and a person who
#: speaks German was refused for answering in it.
VERDICT_WORDS = {"yes": "yes", "no": "no", "ja": "yes", "nein": "no"}


def verdict_word(word: str) -> str:
    """The verdict a word gives, or the empty string when it gives none."""
    return VERDICT_WORDS.get(word.strip().casefold(), "")

_HEX = re.compile(r"^[0-9a-f]+$")
_PUNCTUATION = ".,:;!?()[]{}<>\"'`"


@dataclass(frozen=True)
class Verdict:
    """What the person said about one proposal, read out of their own sentence."""

    answer: str = ""
    at: dt.datetime | None = None
    session: str | None = None
    reason: str = ""

    @property
    def given(self) -> bool:
        return self.answer in VERDICTS


def _tokens(text: str) -> list[str]:
    """One sentence as words, with the punctuation around them dropped.

    Dropped rather than kept, so that "a3f2: yes" reads the way a person means
    it, and split on whitespace only, so that "a3f2 is a yes" cannot.
    """
    return [word.strip(_PUNCTUATION).casefold() for word in text.split() if word.strip(_PUNCTUATION)]


def _answers_beside(words: list[str], position: int) -> list[str]:
    """The verdicts that belong to the id at `position`, and not to another one.

    The word after it always counts. The word before it counts only when no
    other id is claiming it, which is the case the documented sentence makes
    unavoidable: in "a3f2 yes, 7c01 no" the second id has "yes" in front of it
    and "no" behind it, and reading both would make every such sentence
    ambiguous and refuse itself. The "yes" plainly belongs to the id before it.
    """
    found: list[str] = []
    after = verdict_word(words[position + 1]) if position + 1 < len(words) else ""
    if after:
        found.append(after)
    before = verdict_word(words[position - 1]) if position >= 1 else ""
    if before:
        claimed = position >= 2 and _HEX.match(words[position - 2]) and len(words[position - 2]) >= 4
        if not claimed:
            found.append(before)
    return found


def verdict_for(id: str, *, cwd: str | Path | None = None, session: object = None,
                now: dt.datetime | None = None, directory: Path | None = None,
                client: str = "") -> Verdict:
    """The answer the person gave to one proposal, or why there is none.

    The answer is read out of the notes and never taken from the call. That is
    the whole difference: a check that the id occurs and the word occurs lets
    one sentence answering two proposals approve the one that was refused, and
    lets "a3f2 yesterday we reviewed it" count as a yes. Here the word has to
    stand next to the id with nothing between, which is what a person means
    when they write "a3f2 yes, 7c01 no".

    An id answered twice with different words is refused rather than resolved.
    Two answers in one sentence is a sentence nobody should have to reread.
    """
    wanted = id.strip().lower()
    if len(wanted) < 4 or not _HEX.match(wanted):
        return Verdict(reason=f"{id!r} is not a proposal id")
    seen: dict[str, tuple[Prompt, str]] = {}
    for prompt in seen_prompts(cwd=cwd, session=session, now=now, directory=directory,
                               client=client):
        words = _tokens(prompt.text)
        for position, word in enumerate(words):
            # The person types as much of the id as they need, so the word is a
            # prefix of the id rather than the other way round. Four characters
            # is the floor the inbox already refuses below.
            if len(word) < 4 or not _HEX.match(word) or not wanted.startswith(word):
                continue
            for said in _answers_beside(words, position):
                seen.setdefault(said, (prompt, said))
    if not seen:
        return Verdict(
            reason=(
                f"no prompt on this machine answers {wanted}. A proposal is answered by the "
                f"person writing its id and {' or '.join(VERDICT_WORDS)} next to it, as in "
                f"\"{wanted} yes\" or \"{wanted} nein\""
            )
        )
    if len(seen) > 1:
        return Verdict(
            reason=(
                f"{wanted} was answered both ways in what the person typed, so nothing "
                "was written. Ask them which one they meant."
            )
        )
    answer, (prompt, _) = next(iter(seen.items()))
    return Verdict(answer=answer, at=prompt.at, session=prompt.session)


def check(quote: str, *, cwd: str | Path | None = None, session: object = None,
          now: dt.datetime | None = None, directory: Path | None = None,
          minimum: int = MIN_QUOTE_CHARS, client: str = "") -> Consent:
    """Whether this sentence was typed by a person, and where it was seen.

    `minimum` is the floor, and it is a parameter for exactly one caller. A
    proposal is answered with "a3f2 yes", which is eight characters and would
    never clear a floor meant to stop "yes" from authorising a write. What
    stands in for the length there is the shape: a machine generated id in a
    prompt is a signature of having looked at the inbox, which "yes" never was.
    The caller that lowers the floor owes that shape check, and it is not
    lowered anywhere else.
    """
    text = normalise(quote or "")
    if len(text) < minimum:
        return Consent(
            quote=text,
            verified=False,
            reason=(
                f"the quote is shorter than {minimum} characters, "
                "which is not enough of a sentence to recognise"
            ),
        )
    wanted = text.casefold()
    for prompt in seen_prompts(cwd=cwd, session=session, now=now, directory=directory,
                               client=client):
        if wanted in normalise(prompt.text).casefold():
            return Consent(quote=text, verified=True, at=prompt.at, session=prompt.session)
    return Consent(quote=text, verified=False, reason=_why_not(wanted, cwd=cwd, now=now,
                                                              directory=directory))


def _why_not(wanted: str, *, cwd: str | Path | None, now: dt.datetime | None,
             directory: Path | None) -> str:
    """Why a sentence that exists somewhere did not count here.

    The old message said only that no prompt holds the sentence, which reads
    as "you mistyped it". An agent that believes that retries with variants —
    the one behaviour this check exists to discourage. So when the sentence is
    on this machine and was merely filtered out, the reason says which filter
    did it, and the caller can act instead of guess.

    The search behind this message ignores the window and the directory on
    purpose. That is safe because nothing here verifies anything: it only
    explains a refusal that has already happened.
    """
    generic = ("no prompt on this machine holds that sentence. The quote has to be what the "
               "person typed, word for word, in this session")
    # Every file, read directly. Through `seen_prompts` this search inherited
    # the session it was meant to look past: with a stale session name it read
    # one old file, found nothing, and every refusal said only the generic
    # sentence, which is how six of them went unexplained.
    where = Path(directory) if directory else prompt_dir()
    try:
        everything = [p for path in sorted(where.glob("*.jsonl")) for p in _read(path)]
    except OSError:
        return generic
    elsewhere = sorted((p for p in everything if wanted in normalise(p.text).casefold()),
                       key=lambda p: p.at, reverse=True)
    if not elsewhere:
        return generic
    prompt = elsewhere[0]
    moment = now or dt.datetime.now().astimezone()
    here = str(Path(cwd).resolve()) if cwd else ""
    if here and prompt.cwd and not _within(prompt.cwd, here):
        return (
            f"the person did type that sentence, but in {prompt.cwd} — this check ran in "
            f"{here}, and a sentence counts in the directory it was typed in. Do not retry "
            "with a different wording: ask them to say it again here, or run from there"
        )
    if prompt.at < moment - dt.timedelta(hours=WINDOW_HOURS):
        return (
            f"the person did type that sentence, but at {prompt.at:%Y-%m-%d %H:%M}, which is "
            f"older than the {WINDOW_HOURS} hour window. Ask them to say it again"
        )
    return (
        f"the person did type that sentence, in session {prompt.session}, and this server "
        "counts the sessions of the client that started it. If that is this conversation, "
        "begun anew by /clear or a resume, the server still holds the old one: ask the "
        "person to run `/mcp reconnect mabolo`, then try once more. If it is another "
        "session, ask them to say it here"
    )
