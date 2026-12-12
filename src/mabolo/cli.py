"""The `mabolo` command.

Fifteen of them now, and they fall into four kinds. **Setting up**: `init`
creates a vault, a configuration and the wiring, and `uninstall` takes the
wiring away again and leaves the vault. **Being used**: `serve` is the MCP
server a client talks to, `hook` is what a client's own events call, `inbox`
answers what automation suggested, and `extract` mines the prompts this machine
wrote down. **Checking**: `validate` against the format, `doctor` for the
machinery, `lint` for the content, `why` for one entry's provenance, `eval` for
whether the memory still hands over the entry that answers a question, and
`context` for what a session would be handed. **Getting back**: `revert` and
`recover`.

Everything a command decides lives in a module; what is here is the arguments,
the printing and the exit code. `session.py` is the example to follow: it holds
the chain from vault to payload that the CLI, the hook and the server all call,
so none of them can drift into a second answer.

`context` and `hook session-start` build the same payload on purpose, through
the same arguments and the same code. One prints it for a person to read and
argue with, the other wraps it for a client. A tier nobody has looked at is a
tier nobody can argue with, and two code paths to the same payload would mean
the one that was looked at is not the one that ships.

`init` prints its plan before it writes anything and ends with a real check
rather than a success message. The other commands report; the two that write
are `reindex` and `eval --save-baseline`, the second only because it was asked
for by name, and both go through `write.apply` like everything else.

Exit codes: 0 when there is nothing to fix, 1 when the run found something in
the vault, 2 when the command itself could not do its job. Warnings count as
something found, because a script that cannot tell "clean" from "a person should
look at this" will never show anybody the warnings.
"""

from __future__ import annotations

import argparse
import json
import shutil
import signal
import subprocess
import sys
import datetime as dt
from pathlib import Path
from typing import Callable

from dataclasses import dataclass, replace

from . import (
    __version__,
    catchup,
    consent,
    context,
    decide,
    design,
    doctor,
    drift,
    evaluate,
    extract,
    git,
    health,
    improve,
    inbox,
    lint,
    move,
    provenance,
    proposal,
    recall,
    recover,
    reports,
    seen,
    session,
    wiring,
    write,
)
from .config import (
    DEFAULT_BRANCH,
    Config,
    default_actor,
    default_config_path,
    default_vault_path,
    is_approver,
    locale_language,
)
from .errors import MaboloError
from .index import Index
from .schema import (
    DEFAULT_LANGUAGE,
    FIXED_AREAS,
    PROJECT_PREFIX,
    is_language,
    now,
    parse_moment,
    parse_time,
)
from .validate import validate_vault
from .vault import Vault

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_ERROR = 2


def _ask(question: str, default: str, interactive: bool) -> str:
    """One question with a prepared answer. Enter is always enough."""
    if not interactive:
        return default
    shown = default or "none"
    try:
        answer = input(f"{question} [{shown}] ").strip()
    except EOFError:
        return default
    return answer or default


def _starting_language(
    args: argparse.Namespace, existing: Config | None, root: Path, fresh: bool
) -> tuple[str, str]:
    """The language `init` uses, and where it came from, for the plan to say.

    A vault that already declares one keeps it, and a `--language` that says
    otherwise is refused rather than ignored: the vault is not rewritten from
    a flag. A new vault takes the flag, then an earlier configuration on this
    machine, then the locale, and English only when none of them says.
    """
    wanted = args.language.strip().lower() if args.language else None
    if wanted is not None and not is_language(wanted):
        raise MaboloError(f"--language {args.language!r} is a short code such as en or de")
    if not fresh:
        declared = Vault(root).declared_language()
        if wanted is not None and wanted != declared:
            raise MaboloError(
                f"the vault at {root} declares its language as {declared}, and init does not "
                f"change that. Leave out --language {wanted}, or change the vault's index.md"
            )
        return declared, "declared by the vault"
    if wanted is not None:
        return wanted, "from --language"
    if existing is not None:
        return existing.language, f"from {existing.path or 'the configuration'}"
    from_locale = locale_language()
    if from_locale is not None:
        return from_locale, "from the locale, --language to choose another"
    return DEFAULT_LANGUAGE, "the default, --language to choose another"


def cmd_init(args: argparse.Namespace) -> int:
    config_path = _config_path(args) or default_config_path()
    existing = Config.load_if_present(config_path)
    interactive = sys.stdin.isatty() and not args.yes

    vault_default = str(
        Path(args.vault).expanduser() if args.vault
        else (existing.vault if existing else default_vault_path())
    )
    actor_default = args.actor or (existing.actor if existing else Config.default().actor)
    remote_default = args.remote if args.remote is not None else (existing.remote_url if existing else "")

    if existing and interactive:
        print(f"A configuration already exists at {config_path}. Enter keeps each answer.\n")

    # Resolved, because a relative path in the configuration means a different
    # vault depending on where the next command is run from.
    vault_path = Path(_ask("Where should the vault live?", vault_default, interactive)).expanduser().resolve()
    actor = _ask("Who approves entries? (human:<id>)", actor_default, interactive)
    if not is_approver(actor):
        raise MaboloError(f"{actor!r} is not a usable actor. Use human:<id>, for instance human:alex.")
    remote = _ask(
        "Git remote for syncing between machines, empty for a local vault",
        remote_default or "",
        interactive,
    )

    # Built from what the file already said, so that a key this version does not
    # know survives, and so that "the vault came from the environment" is not
    # lost on the way: without it, one run with MABOLO_VAULT set would write
    # that path into the file for good.
    base = existing or Config.default()
    config = replace(
        base,
        vault=vault_path,
        actor=actor,
        remote_url=remote or None,
        path=config_path,
        vault_from_environment=base.vault_from_environment and not args.vault and vault_path == base.vault,
    )
    # The language is written into a vault that is being created, and left
    # alone in one that already declares its own. `init` is safe to run twice,
    # and a second run must not quietly restate what the vault says about
    # itself from a file on this machine. The configuration follows the vault
    # it adopts, so that it never names one language while the vault names
    # another, and a second vault started here begins like this one.
    fresh = not Vault(config.vault).is_initialised()
    language, source = _starting_language(args, existing, config.vault, fresh)
    config = replace(config, language=language)
    vault = Vault(
        config.vault,
        areas=tuple(config.areas),
        language=language if fresh else None,
    )

    print("\nPlan")
    for action in vault.plan():
        print(action.render(vault.root))
    print(f"  {'use':7} language {language}  ({source})")
    print(f"  {'exists' if config_path.exists() else 'create':7} {config_path}  (configuration)")
    if remote and not args.no_git:
        # Through redact(), like every other place a URL is shown: this line
        # used to print the password and the next one the redacted form.
        print(f"  {'set':7} remote origin -> {git.redact(remote)}")
    if args.no_git:
        print("  skip    Git, because --no-git was passed")
    findings = [] if args.no_clients else [
        one for client in wiring.installed() for one in wiring.survey(client)
    ]
    for finding in findings:
        for line in finding.render():
            print(f"  {line}")
    print("\nNothing outside these paths is touched. The vault keeps working if Mabolo is removed.")

    if args.dry_run:
        print("\nDry run, nothing written.")
        return EXIT_OK
    if interactive:
        try:
            if input("\nDo it? [Y/n] ").strip().lower() in ("n", "no"):
                print("Nothing written.")
                return EXIT_OK
        except EOFError:
            pass

    print()
    actions = vault.initialise()
    for action in actions:
        print(action.render(vault.root))
    # The configuration is written before Git runs, so a failing hook or a
    # missing identity cannot leave a vault behind that nothing points at.
    saved = config.save(config_path)
    print(f"  create  {saved}  (configuration, mode 600)")
    git_result = None
    if not args.no_git:
        git_result = vault.git_initialise(branch=config.remote_branch)
        print(f"  git     {git_result.message}")
        if remote and git_result.completed:
            print(f"  git     {vault.git_set_remote(remote)}")

    # The functional check: read back what was written, and validate the vault.
    print("\nCheck")
    reread = Config.load(saved)
    print(f"  configuration reads back, vault {reread.vault}, approver {reread.actor}")
    print(f"  the vault declares its language as {vault.declared_language()} in index.md")
    report = vault.validate()
    print(f"  {report.render(vault.root)}")
    if not vault.is_initialised():
        raise MaboloError("the vault has no index.md after init, which should not happen")
    if report.ok and not report.warnings:
        count = len(report.entries)
        print(f"\nThe vault is valid and holds {count} entries." if count else "\nThe vault is empty and valid.")
    elif report.ok:
        print("\nThe vault was created. The warnings above are worth a look.")
    else:
        print("\nThe vault was created, but the files above need attention.")
    if git_result is not None and not git_result.completed:
        # Git was asked for and did not happen. Saying so in passing and exiting
        # 0 is how a script concludes the vault is versioned when it is not.
        print("Git was requested but the repository has no commit yet, see the line above.")
    # Only a client that says something else is in the way. One that says
    # nothing yet is what `init` is for, and one that already says what we
    # would write needs no second thought.
    blocked = [] if args.rewire else [
        f for f in findings if f.verdict in (wiring.DIFFERENT, wiring.UNREADABLE)
    ]
    for finding in findings:
        if finding.settled:
            continue
        if finding in blocked:
            # Left exactly as it is. An entry somebody wrote themselves is
            # their decision, and overwriting it quietly is the kind of repair
            # this tool refuses. The line above already showed both versions.
            print(f"  kept    {finding.slot.path}, run `mabolo init --rewire` to replace it")
            continue
        wiring.apply(finding, rewire=args.rewire)
        print(f"  wired   {finding.slot.path}")
    if findings and not blocked:
        # The real functional check for this half: read the files back and see
        # that every one of them now holds what we would write.
        again = [one for client in wiring.installed() for one in wiring.survey(client)]
        print(f"  every wired client reads back, {sum(1 for f in again if f.settled)} of {len(again)}")

    if not report.ok or blocked or (git_result is not None and not git_result.completed):
        return EXIT_FINDINGS
    return EXIT_OK if not report.warnings else EXIT_FINDINGS


def cmd_validate(args: argparse.Namespace) -> int:
    vault = _vault_from(args)
    report = validate_vault(vault.root, vault.areas)
    print(report.render(vault.root, show_warnings=not args.errors_only))
    if not report.ok:
        return EXIT_FINDINGS
    # With --errors-only the warnings were not shown, so they cannot be what the
    # caller is being told about, and a clean exit is the honest answer.
    return EXIT_OK if args.errors_only or not report.warnings else EXIT_FINDINGS


#: Where a session is standing. It lives in `session.py` with the rest of the
#: chain every caller shares, and is named here because three tests and six
#: call sites in this file grew up with it.
repo_root = session.repo_root


def _budget_at_most(flag: str, value: int, ceiling: int) -> None:
    """A budget is a ceiling, so an argument may only come in under it."""
    if value < 1:
        # A budget of zero or less prints "budget -1" above an empty payload,
        # which is arithmetic rather than an answer.
        raise MaboloError(f"{flag} is a whole number of tokens, at least 1")
    if value > ceiling:
        raise MaboloError(
            f"{flag} is {value}, over the {ceiling} this version ships with. "
            "A budget can be lowered here, not raised: raising it is how a ceiling stops being one."
        )


def _start(
    args: argparse.Namespace, vault: Vault, folder: str, as_of: "dt.datetime | None"
) -> session.Start:
    """One session start, with the arguments unpacked exactly once.

    The clock and the working directory are already decided by the time this is
    called: `session.start` reads files, and reading either of those would put
    a second answer to "when is now" inside the library.
    """
    return session.start(
        vault,
        folder=folder,
        as_of=as_of,
        given_project=args.project,
        no_project=args.no_project,
        target_tokens=args.budget,
        project_tokens=args.project_budget,
        host=None if args.no_host else ((args.host or "").strip().lower() or reports.host()),
    )


def cmd_context(args: argparse.Namespace) -> int:
    """Print the session index: what a session would be handed at its start."""
    vault = _vault_from(args)
    # A budget may be lowered from the command line and never raised. Raising
    # it is how a ceiling stops being one: the flag is always to hand, and the
    # next person who finds a payload cut short reaches for it instead of for
    # the reason. Lowering is safe, because it can only make a session cheaper
    # than the contract promises.
    _budget_at_most("--budget", args.budget, context.DEFAULT_TARGET_TOKENS)
    _budget_at_most("--project-budget", args.project_budget, context.DEFAULT_PROJECT_TOKENS)
    as_of = None
    if args.as_of:
        as_of = parse_moment(args.as_of)
        if as_of is None:
            raise MaboloError(f"{args.as_of!r} is not a date. Use 2026-09-18 or a full timestamp.")
        if as_of.year < 2:
            # Seven days before year one is not a date Python can express, and
            # the resulting OverflowError would leave this command as a
            # traceback rather than a sentence.
            raise MaboloError(f"{args.as_of!r} is too far back to count a week from")
    elif not args.no_clock:
        as_of = now()

    started = _start(args, vault, repo_root(Path.cwd()).name, as_of)
    payload, documents, source = started.payload, started.documents, started.source
    print(payload.text())
    print()
    when = "no moment given, so nothing counts as recent" if as_of is None else f"as of {as_of.isoformat()}"
    # From the payload rather than from the arguments, so the line describes
    # what was built and not what was asked for.
    where = f"project {payload.project}" if payload.project else "no active project"
    machine = f", machine {payload.host}" if payload.host else ", no machine"
    print(f"{where}, {source}{machine}, {when}")
    if not session.has_project_area(payload):
        print(f"there is no project/{payload.project} in this vault, so nothing was added for it")
    named = f", {len(payload.named)} named only" if payload.named else ""
    print(
        f"{len(payload.shown)} of {payload.total} entries described{named}, "
        f"about {payload.cost()} tokens, estimated, budget {payload.target_tokens}"
    )
    if payload.cut:
        # Said out loud rather than left to the count above: the rule chose
        # these and the budget took them away again, which is the one thing a
        # person may want to fix by raising the budget.
        print(f"{payload.cut} chosen {'entry' if payload.cut == 1 else 'entries'} did not fit in the budget")
    if payload.core or payload.unseated:
        print(
            f"{len(payload.core)} of {context.CORE_SEATS} seats taken by standing rules, "
            f"about {payload.core_cost()} tokens"
        )
    for name, why in payload.unseated:
        print(f"  no seat: {name} ({why})")
    if args.why_not:
        # After the counts rather than instead of them: the counts say how much
        # is missing, and this says which lever moves each piece of it.
        print()
        rows = context.why_not(payload, documents)
        if not rows:
            print("every entry in this vault has a line of its own")
        for name, reason in rows:
            print(f"  {name}  {reason}")
    if payload.core_is_full:
        # A finding, not a failure: the vault still works, and everything it
        # holds is still readable. But a rule that did not get a seat is not
        # being followed, and nobody decides what nobody is told.
        return EXIT_FINDINGS
    return EXIT_OK


#: The one sentence a session gets when Mabolo is installed and not set up. Not
#: an error: nothing is wrong, the person simply has not been asked yet, and a
#: hook that stayed silent would leave them wondering whether it works at all.
NO_CONFIG = "Mabolo has no vault configured yet. Run `mabolo init` to set one up."


class _OutOfTime(Exception):
    """Raised by the alarm when a session start has taken too long."""


#: The longest a deadline may be set to, and the shortest. A hook that was
#: handed a nonsensical `--seconds` is still a hook: it clamps, says so on
#: stderr, and runs. Refusing would be the one thing it must never do.
MIN_SECONDS, MAX_SECONDS = 0.01, 3600.0


#: What each hook answers, how long its client waits, and what to call it in a
#: message. From `wiring`, which writes those same event names into a client's
#: configuration: one source, so a rename cannot leave the two disagreeing.
HOOK_SECONDS = wiring.HOOK_SECONDS
PROMPT_SECONDS = wiring.PROMPT_SECONDS
HookContract = wiring.HookContract
SESSION_START = wiring.SESSION_START
PROMPT = wiring.PROMPT
PRETOOL = wiring.PRETOOL

#: Where a client puts the path a tool is reaching for. Several spellings,
#: because this is the one hook whose input is a tool's own arguments, and
#: those differ per tool and per client. An unknown shape is silence, never a
#: guess: a rule raised for the wrong file is worse than no rule.
PATH_KEYS = ("file_path", "path", "notebook_path", "filePath")


def cmd_hook_session_start(args: argparse.Namespace) -> int:
    """What a session starts with, as a client's hook expects it."""
    return _run_hook(args, SESSION_START, _session_payload)


def cmd_hook_prompt(args: argparse.Namespace) -> int:
    """The entry a prompt should have known about, or nothing at all."""
    return _run_hook(args, PROMPT, _prompt_payload)


def cmd_inbox(args: argparse.Namespace) -> int:
    """Show what automation suggested, or answer it.

    With no verdicts it lists and changes nothing. With them it is the one
    place a proposal becomes an entry, and the person typing into their own
    shell is the consent: the quote gate stands in front of an agent's tool
    call, not in front of a person's keyboard.
    """
    config, vault = _setup(args)
    actor, remote, branch = config.target() if config else (default_actor(), None, None)

    if remote:
        # A clone gives you the remote's branches as remote refs and no local
        # branch, so an inbox filed on another machine was invisible here for
        # ever: every other operation on it is triggered by somebody filing or
        # answering, and neither happens if nothing is listed.
        rebuilt = inbox.sync(vault.root, remote=remote, ledger_branch=branch)
        if not rebuilt.ok:
            _say(f"mabolo: the inbox could not be brought up to date, {rebuilt.message}")
    listing = inbox.read(vault.root)
    for broken in listing.unreadable:
        # Named every time and never dropped: it is the only copy of somebody's
        # suggestion, and a file that cannot be read is not a file that can be
        # thrown away.
        _say(f"mabolo: {broken}")
    if not args.verdicts:
        if not listing.proposals:
            print("nothing is waiting.")
            return EXIT_FINDINGS if listing.unreadable else EXIT_OK
        for one in listing.proposals:
            print(one.line())
        print("")
        print("Answer with `mabolo inbox <id> yes` or `<id> no`, ids may be shortened.")
        return EXIT_OK

    # Every id is resolved before anything is written, so a typo in the last
    # pair refuses the whole line instead of leaving half of it carried out.
    decisions = [
        (proposal.resolve(wanted, listing.proposals), approved)
        for wanted, approved in _verdicts(args.verdicts)
    ]
    # One id twice on one line is refused, whichever way round: `a3f2 yes a3f2
    # no` answered it twice and wrote both lines, and two shortened ids that
    # resolve to the same proposal are the same mistake.
    seen: set[str] = set()
    for one, _ in decisions:
        if one.id in seen:
            raise MaboloError(f"{one.id} is answered twice on this line. Answer it once.")
        seen.add(one.id)
    # Then each answer on its own. One proposal a yes cannot carry out used to
    # stop the loop, and every answer after it, a no included, was dropped
    # without a word; the person had to notice which ids were still listed.
    failed = 0
    for one, approved in decisions:
        try:
            answered = decide.answer(
                vault, one, approved=approved, by=actor, remote=remote, branch=branch
            )
        except MaboloError as wrong:
            failed += 1
            _say(f"mabolo: {one.id} was not answered: {wrong}")
            continue
        print(answered.line())
        failed += not answered.ok
    if failed:
        _say(f"mabolo: {failed} of {len(decisions)} not done, the rest went through.")
    return EXIT_FINDINGS if failed else EXIT_OK


def _verdicts(words: list[str]) -> list[tuple[str, bool]]:
    """`a3f2 yes 7c01 no` as pairs, or an error naming what was not understood.

    Refused rather than guessed at. A word that is neither an id nor a verdict
    in a line that answers proposals is a typo, and the two ways of guessing
    are "skip it" and "assume yes", both of which write something nobody asked
    for.
    """
    if len(words) % 2:
        raise MaboloError("every id needs an answer: `mabolo inbox a3f2 yes 7c01 no`")
    out: list[tuple[str, bool]] = []
    for wanted, said in zip(words[0::2], words[1::2]):
        answer = consent.verdict_word(said)
        if not answer:
            raise MaboloError(f"{said!r} is not an answer. It is yes or no, ja or nein.")
        out.append((wanted, answer == "yes"))
    return out


def cmd_uninstall(args: argparse.Namespace) -> int:
    """Take Mabolo out of the clients, and leave the vault exactly where it is.

    The whole promise of the thing is that removing it costs you nothing, so
    this has to be the command that proves it: the wiring goes, the disposable
    notes go, and the vault and its configuration are not touched. A tool that
    took your notes with it when it left was never yours.
    """
    slots = [one for client in wiring.installed() for one in wiring.slots(client)]
    state = consent.state_home() / "mabolo"
    config_path = _config_path(args) or default_config_path()
    config = Config.load_if_present(config_path)

    print("Plan")
    for slot in slots:
        print(f"  unwire  {slot.path}")
    print(f"  {'delete' if state.is_dir() else 'absent':7} {state}  (prompt notes and what a session was shown)")
    print(f"  {'keep':7} {config_path}  (configuration)")
    if config:
        print(f"  {'keep':7} {config.vault}  (the vault, and every entry in it)")
    if args.dry_run:
        print("\nDry run, nothing removed.")
        return EXIT_OK
    if sys.stdin.isatty() and not args.yes:
        try:
            if input("\nDo it? [y/N] ").strip().lower() not in ("y", "yes"):
                print("Nothing removed.")
                return EXIT_OK
        except EOFError:
            return EXIT_OK

    print()
    for slot in slots:
        print(f"  {'unwired' if wiring.remove(slot) else 'nothing':8} {slot.path}")
    if state.is_dir():
        shutil.rmtree(state, ignore_errors=True)
        print(f"  removed  {state}")
    print("\nThe vault is untouched. It is Markdown in a Git repository and needs nothing of ours.")
    return EXIT_OK


def cmd_extract(args: argparse.Namespace) -> int:
    """Mine the prompts this machine wrote down for sentences worth keeping.

    The notes are the transcript, not a client's session file. They are already
    redacted, capped and expiring, they look the same whatever wrote them, and
    the gate that insists a quote appears verbatim in a real message compares
    against exactly these lines rather than across two formats.

    Nothing reaches the vault here. Every sentence that survives the gates is a
    proposal waiting on the inbox branch for the person to answer, and the id is
    derived from the sentence, so running this twice over the same notes files
    nothing twice.
    """
    config, vault = _setup(args)
    if not config or not config.extract_command:
        raise MaboloError(
            "extraction has no model configured, so there is nothing to ask. Put the command "
            "that reads a prompt on stdin and writes JSON on stdout into [extract] command "
            "in your configuration."
        )
    prompts = consent.seen_prompts(session=args.session, window_hours=args.hours, now=now())
    if not prompts:
        print(f"no prompts written down in the last {args.hours} hours, nothing to read.")
        return EXIT_OK

    found = extract.extract(
        list(reversed(extract.from_notes(prompts))),
        vault=vault,
        runner=extract.command_runner(config.extract_command),
        session=args.session or "",
    )
    for line in found.report.lines():
        print(line)
    filed = 0
    actor, remote, ledger_branch = config.target()
    for one in found.proposals:
        # The same check a tool call gets, so that what extraction files is
        # something a yes can carry out, and so that the README is true of both.
        try:
            decide.check(vault, one, by=actor)
        except MaboloError as wrong:
            print(f"  {one.id} {one.action} {one.target}: not filed, {wrong}")
            continue
        # No `branch` here. That argument names the inbox's own branch, and
        # handing it the branch the vault lives on would rebuild `main` as one
        # parentless commit holding nothing but proposals.
        result = inbox.file(vault.root, one, remote=remote, ledger_branch=ledger_branch)
        if result.outcome in (inbox.ALREADY, inbox.ANSWERED):
            continue
        if not result.ok:
            # A double refusal from the remote leaves it on neither branch, and
            # counting it as waiting was a claim about something that is not.
            print(f"  {one.id} {one.action} {one.target}: not filed, {result.message}")
            continue
        filed += 1
        print(f"  {one.id} {one.action} {one.target}: {result.message}")
    print(f"\n{filed} waiting for an answer. Read them with `mabolo inbox`.")
    return EXIT_OK


def cmd_doctor(args: argparse.Namespace) -> int:
    """Say whether the machinery is sound, findings first.

    Exit 1 on a finding **or** on a check that could not be run. A check nobody
    could make is not a clean one, and counting it as clean is the exact
    failure this whole report exists to prevent.
    """
    config = Config.load_if_present(_config_path(args))
    root = Path(args.path).expanduser() if args.path else (config.vault if config else None)
    folder = repo_root(Path.cwd())
    project = None
    waiting: list[doctor.Pending] | None = None
    if root and root.is_dir():
        vault = Vault(root, areas=tuple(config.areas) if config else FIXED_AREAS)
        if vault.is_initialised():
            project = context.project_for(folder.name, {e.area for e in vault.entries()})
        try:
            waiting = [
                doctor.Pending(name=one.id, at=one.filed_on() or now())
                for one in inbox.pending(root)
            ]
        except MaboloError:
            # The inbox lives on a branch, and a vault that has none is not a
            # vault with a problem. Left as None it is reported as a check that
            # did not run, which is the honest answer either way.
            waiting = None
    report = doctor.examine(
        config,
        config_path=_config_path(args),
        root=root,
        clients=[path for one in wiring.installed() for path in wiring.files_of(one)],
        pending=waiting,
        project=project,
        repository=folder,
    )
    print(report.render())
    return EXIT_OK if report.ok else EXIT_FINDINGS


def cmd_lint(args: argparse.Namespace) -> int:
    """Say whether the content has gone stale or tangled.

    The other half of the pair. `doctor` asks whether the machinery is sound;
    this asks about the entries themselves, and a report that mixed the two is
    the one nobody finishes.
    """
    vault = _vault_from(args)
    moment = now()
    if args.as_of:
        moment = parse_moment(args.as_of)
        if moment is None:
            raise MaboloError(f"{args.as_of!r} is not a date. Use 2026-09-18 or a full timestamp.")
    found = lint.inspect(
        vault.entries(),
        root=vault.root,
        moment=moment,
        language=vault.declared_language(),
    )
    print(lint.render(found))
    return EXIT_OK if not found else EXIT_FINDINGS


def cmd_revert(args: argparse.Namespace) -> int:
    """Undo one commit, as a commit of its own that says what it is."""
    config, vault = _setup(args)
    actor, remote, branch = config.target() if config else (default_actor(), None, None)
    plan = recover.plan_revert(vault.root, args.commit)
    print(plan.render())
    if plan.empty:
        return EXIT_OK
    if args.dry_run:
        return EXIT_OK
    result = recover.carry_out(
        vault.root,
        plan,
        actor=actor,
        kind="revert",
        derive=vault.index_changes,
        remote=remote,
        branch=branch,
    )
    print(result.message)
    return EXIT_OK if result.ok else EXIT_FINDINGS


def cmd_reindex(args: argparse.Namespace) -> int:
    """Rebuild the indexes that no longer match the entries beside them.

    **The repair for the one way an index goes stale that nothing else sees.**
    A write derives the indexes it made wrong and commits them alongside the
    entry, so the tools keep themselves straight. What they cannot see is a
    change that did not come through them: a file created in Obsidian, a merge,
    a commit made by hand. That lands next to the entries without deriving
    anything, and the folder's index quietly describes a vault that no longer
    exists. `mabolo init` would fix it, but init is for a vault that does not
    exist yet, and reaching for it to repair a live one is how a person ends up
    running the wrong command on the right problem.

    It goes through the same door as every other mutation -- lock, commit with
    a trailer, push with a lease -- because an index is a file in the vault and
    a repair that wrote it any other way would be a second way to change one.
    """
    config, vault = _setup(args)
    actor, remote, branch = config.target() if config else (default_actor(), None, None)
    changes = vault.stale_indexes()
    if not changes:
        print("every index matches the entries beside it")
        return EXIT_OK
    print(f"{len(changes)} index file(s) do not match the entries beside them:")
    for change in changes:
        print(f"  {change.path}")
    if args.dry_run:
        return EXIT_FINDINGS
    # What was printed is the preview. The repair itself is worked out again
    # under the lock, after the vault has caught up: an index derived before
    # could leave out an entry that arrived in between. See `write.apply`.
    result = write.apply(
        vault.root,
        [],
        f"rebuild {len(changes)} index file(s)",
        actor=actor,
        kind="reindex",
        remote=remote,
        branch=branch,
        derive=lambda _: vault.stale_indexes(),
    )
    print(result.message)
    return EXIT_OK if result.ok else EXIT_FINDINGS


def cmd_move_area(args: argparse.Namespace) -> int:
    """Rename an area, because the project that keeps its memory there was.

    A session finds a project's memory by the folder it is running in, so a
    renamed repository with an unrenamed area is a memory that is all still
    there and none of which arrives. Nothing reports that on its own, which is
    what makes it worth a command rather than a careful afternoon.

    The plan is printed before anything is written, and `--dry-run` stops
    there, because the last section of it is the part a person has to read: the
    sentences that still say the old name and that this command refuses to
    decide about.
    """
    config, vault = _setup(args)
    actor, remote, branch = config.target() if config else (default_actor(), None, None)
    made = move.plan(vault, args.old, args.new)
    print(made.render())
    if args.dry_run:
        return EXIT_FINDINGS
    result = move.carry_out(vault, made, actor=actor, remote=remote, branch=branch)
    print(f"\n{result.message}")
    return EXIT_OK if result.ok else EXIT_FINDINGS


def cmd_recover(args: argparse.Namespace) -> int:
    """Put files back, or push what this clone has, and never decide a merge."""
    config, vault = _setup(args)
    if args.what == "push":
        branch = args.branch or (config.remote_branch if config else DEFAULT_BRANCH)
        standing = recover.push(vault.root, remote=args.remote, branch=branch)
        print(standing.render())
        return EXIT_OK if standing.pushed else EXIT_FINDINGS

    actor, remote, branch = config.target() if config else (default_actor(), None, None)
    plan = recover.plan_files(vault.root, args.files)
    print(plan.render())
    if plan.empty or args.dry_run:
        return EXIT_FINDINGS if plan.note else EXIT_OK
    result = recover.carry_out(
        vault.root,
        plan,
        actor=actor,
        kind="recover",
        derive=vault.index_changes,
        remote=remote,
        branch=branch,
    )
    print(result.message)
    return EXIT_OK if result.ok and not plan.note else EXIT_FINDINGS


def cmd_why(args: argparse.Namespace) -> int:
    """Print where one entry came from, and whether what it watches has moved.

    Two modules answer that, and neither may call the other: provenance reads
    the file and the history, drift asks the repository the session is standing
    in. Only a caller knows both, which is why the anchor note is set here and
    not inside either of them. Left unset, the report says the question was
    never asked, which is the honest answer and not the same as "it is fine".
    """
    vault = _vault_from(args)
    found = provenance.of(vault, args.entry)
    if found.anchor:
        entry = provenance.find(vault, args.entry)
        folder = repo_root(Path.cwd())
        areas = {e.area for e in vault.entries()}
        judged = drift.judge(
            entry,
            project=context.project_for(folder.name, areas),
            repository=folder,
            moment=now(),
        )
        found = replace(found, anchor_note=judged.reason)
    print(found.render())
    return EXIT_OK


def cmd_reports(args: argparse.Namespace) -> int:
    """List what went wrong with Mabolo itself, or settle one problem by hand.

    Open problems only, unless `--all`: one that was fixed or looked at stays on
    record, and comes back here by itself the next time it happens.
    """
    if args.sync:
        # What the session start leaves running in the background. It has
        # nobody to tell, so it says nothing and never fails.
        try:
            _reports_elsewhere(args)
        except Exception:
            pass
        return EXIT_OK
    elsewhere = [] if args.local else _reports_elsewhere(args)
    if args.close:
        if not reports.settle(args.close, reports.CLOSED, note=args.note or "", elsewhere=elsewhere):
            raise MaboloError(f"there is no problem {args.close!r}. `mabolo reports --all` lists them.")
        if not args.local:
            _reports_elsewhere(args)
        print(f"{args.close} is closed. It opens again if it happens once more.")
        return EXIT_OK
    shown = reports.problems(elsewhere) if args.all else reports.open_problems(elsewhere)
    if not shown:
        print("nothing is waiting." if not args.all else "nothing was ever reported on this machine.")
        return EXIT_OK
    for problem in shown:
        print(reports.line(problem))
    if args.all:
        return EXIT_OK
    print(f"\n`mabolo improve` takes the first one, `mabolo improve --problem <id>` another.")
    return EXIT_OK


def cmd_improve(args: argparse.Namespace) -> int:
    """Hand one recorded problem to an agent, and push its fix if it holds."""
    config = Config.load_if_present(_config_path(args))
    elsewhere = _reports_elsewhere(args)
    if args.dry_run:
        problem = improve.choose(args.problem, elsewhere)
        if problem is None:
            print("no problem is waiting.")
            return EXIT_OK
        print(improve.prompt_for(problem, args.model))
        return EXIT_OK
    done = improve.run(
        Path(args.repo or Path.cwd()),
        wanted=args.problem,
        model=args.model,
        guard=config.improve_guard if config else [],
        share=config.improve_share if config else [],
        install=not args.no_install,
        elsewhere=elsewhere,
    )
    # Published again, so the other machines learn what became of it.
    _reports_elsewhere(args)
    print(done.message)
    return EXIT_OK if done.status != improve.KEPT else EXIT_ERROR


def _reports_elsewhere(args: argparse.Namespace) -> list[dict]:
    """Publish this machine's reports and fetch the other machines', when the
    vault has a remote. Nothing, and a line on stderr, when that fails."""
    config = Config.load_if_present(_config_path(args))
    if config is None:
        return []
    _, remote, _ = config.target()
    try:
        return reports.sync(config.vault, remote)
    except MaboloError as exc:
        _say(f"mabolo: the other machines' reports are not included ({exc})")
        return []


def _publish_reports_later(args: argparse.Namespace) -> None:
    """Start a sync of this machine's reports that outlives the hook.

    Only when the record changed since it was last published, which is
    almost never. It runs on its own, because a fetch and a push do not fit
    into the deadline of a session start, and nothing waits for it.
    """
    if not reports.needs_sync():
        return
    _start_quietly(_myself(args, "reports", "--sync"))


def _myself(args: argparse.Namespace, *rest: str) -> list[str]:
    """How this program starts a copy of itself, with the same configuration.

    `-P` keeps the working directory off the import path. `-m` puts it first
    otherwise, and the working directory is the session's project: a
    `mabolo.py`, a `yaml.py` or an innocent `types.py` there was imported in
    place of the real one, silently and about once a minute.
    """
    given = _config_path(args)
    return [sys.executable, "-P", "-m", "mabolo", *(["--config", str(given)] if given else []), *rest]


def _start_quietly(argv: list[str]) -> None:
    """Start a process that outlives this one, with nothing to talk back on.

    A session of its own, so the client does not wait for it or end it with
    the hook, and no pipes, so nothing holds the hook's output open.
    """
    try:
        subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass


def cmd_serve(args: argparse.Namespace) -> int:
    """Run the MCP server on stdin and stdout until the client goes away.

    The import of the SDK happens here rather than at the top of the file. It
    costs a third of a second, and the prompt hook, which shares this module,
    has two seconds in total to say something useful.
    """
    from .server import Settings, build

    config, vault = _setup(args)
    if not vault.is_initialised():
        raise MaboloError(f"{vault.root} is not a Mabolo vault. Run `mabolo init` first.")
    actor, remote, branch = config.target() if config else (default_actor(), None, None)
    settings = Settings(
        actor=actor,
        remote=remote,
        branch=branch,
        read_only=bool(args.read_only),
        cwd=Path.cwd(),
        session=args.session or None,
        client=consent.client(),
    )
    build(vault, settings).run("stdio")
    return EXIT_OK


def cmd_hook_pretool(args: argparse.Namespace) -> int:
    """The standing rules about the kind of file a tool is about to touch."""
    return _run_hook(args, PRETOOL, _pretool_payload)


def _run_hook(
    args: argparse.Namespace,
    contract: HookContract,
    payload: "Callable[[argparse.Namespace], str]",
) -> int:
    """Run one hook inside the guarantees every hook makes.

    **It never fails.** Whatever happens it exits 0, and a session that gets
    nothing starts the way it would have without Mabolo installed. A memory
    that can stop a session from starting is worse than no memory: the failure
    arrives before the person has typed anything and looks like the agent is
    broken. So the net is `BaseException`, not a list of the failures somebody
    thought of: the list left out `TypeError` from a client that sent an object
    where a path belongs, and `RecursionError` from a deeply nested event, and
    both of those ended a session start with a traceback.

    **The deadline covers the writing too.** Setting up the timer, building the
    payload and printing it are all inside it. Printing used to happen after
    the timer was cancelled, so a client that had stopped reading its pipe
    could hang the very hook whose whole promise is not to.
    """
    seconds = _deadline(args, contract)
    try:
        previous = signal.signal(signal.SIGALRM, _raise_out_of_time(seconds))
        try:
            signal.setitimer(signal.ITIMER_REAL, seconds)
            text = payload(args)
            if text:
                print(json.dumps(_hook_output(contract.event, text)))
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
    except SystemExit:
        raise
    except BaseException as exc:
        # On stderr, where a person debugging the hook will look and a session
        # will not, and written down, so that the next session start can say
        # it once. The exit code stays 0: see the docstring.
        _say(f"mabolo: {contract.label} gave up ({type(exc).__name__}: {exc})")
        health.record(contract.label, f"{type(exc).__name__}: {exc}")
    return EXIT_OK


def _deadline(args: argparse.Namespace, contract: HookContract) -> float:
    """The deadline this run will use, whatever was asked for.

    A hook cannot refuse to run over an argument. `--seconds 0` disabled the
    timer outright, which is the opposite of what a deadline is for, and `nan`
    or a number too large for the platform raised before the guard was even
    armed.
    """
    asked = args.seconds
    if not isinstance(asked, (int, float)) or asked != asked:  # NaN is not equal to itself
        asked = contract.seconds
    seconds = min(max(float(asked), MIN_SECONDS), MAX_SECONDS)
    if seconds != asked:
        _say(f"mabolo: {contract.label} deadline {args.seconds} is out of range, using {seconds}")
    return seconds


def _say(message: str) -> None:
    """One line to stderr, and never a failure of its own.

    Even this can raise: stderr may be closed or full. A hook that died while
    explaining why it gave up would break the promise it was in the middle of
    keeping.
    """
    try:
        print(message, file=sys.stderr)
    except (OSError, ValueError):
        pass


def _prompt_payload(args: argparse.Namespace) -> str:
    """The block a prompt is interrupted with, or an empty string for silence."""
    event = _hook_event()
    prompt = args.prompt or event.get("prompt") or ""
    if not isinstance(prompt, str) or not prompt.strip():
        return ""
    if not args.no_record:
        # Before anything else, and regardless of what this hook goes on to
        # say. Quiet recall is off by default and returns nothing most of the
        # time; the note is what a write tool checks a quote against later, and
        # tying it to the tier that usually stays silent would mean the gate
        # only works on the prompts that happened to find an entry.
        consent.record(prompt, cwd=event.get("cwd"), session=event.get("session_id"),
                       client=consent.lineage())
    config_path = _config_path(args) or default_config_path()
    if not args.path and not config_path.exists():
        # Silence, not the sentence the session start gives. That one is said
        # once when a session begins; said again on every prompt it would be
        # the tool nagging about its own setup.
        return ""
    config = Config.load_if_present(config_path)
    vault = _vault_from(args, config)
    if not vault.is_initialised():
        return ""
    # The catch-up starts after the search, not before: it moves files, and
    # this hook should not read a vault halfway through being moved forward.
    # And whatever came of the search: a vault this session can no longer
    # read, or not in time, is the one that most needs what another machine
    # fixed.
    try:
        with Index.build(vault.entries(), language=vault.declared_language()) as index:
            text = recall.block(index.search(prompt, limit=recall.LIMIT).hits)
    except _OutOfTime:
        # The deadline is spent and its timer with it. Starting the catch-up
        # gets a moment of its own, still inside what the client waits.
        _within(CATCH_UP_START_SECONDS, _catch_up_later, args, config)
        raise
    except BaseException:
        _catch_up_later(args, config)
        raise
    _catch_up_later(args, config)
    return text


#: What starting a catch-up may take once the prompt's own deadline is spent.
#: The client waits a second longer than the hook's deadline.
CATCH_UP_START_SECONDS = 0.25


def _within(seconds: float, call: "Callable[..., None]", *args: object) -> None:
    """Run `call` under a deadline of its own, and drop it when that runs out.

    Only inside a hook, where the alarm raises `_OutOfTime`: anywhere else the
    alarm's default is to end the process, so nothing is armed there.
    """
    if signal.getsignal(signal.SIGALRM) in (signal.SIG_DFL, signal.SIG_IGN, None):
        call(*args)
        return
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        call(*args)
    except _OutOfTime:
        pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def _catch_up_later(args: argparse.Namespace, config: Config | None) -> None:
    """Start a catch-up that outlives the prompt hook, when the last one is old.

    A session start catches up, and a session that never ends would otherwise
    read the vault of the day it began. The fetch does not fit into the two
    seconds a prompt has, so it runs on its own, and what it brings is there for
    the next read. Only for the configured vault and only when it has a remote,
    as at the session start.

    Nothing here may cost the prompt its answer, which is already worked out
    when this runs, so nothing here raises.
    """
    try:
        if args.path or getattr(args, "no_fetch", False) or config is None:
            return
        _, remote, _ = config.target()
        # Claimed before the process starts, so a burst of prompts, or two
        # sessions prompting at once, start one and not several.
        if remote and catchup.claim():
            _start_quietly(_myself(args, "hook", "catch-up"))
    except _OutOfTime:
        # The hook's own deadline, which this must not eat: the answer would
        # then be printed with no timer left to bound it.
        raise
    except Exception:
        pass


def cmd_hook_catch_up(args: argparse.Namespace) -> int:
    """What the prompt hook leaves running: bring the vault forward, quietly.

    Nobody waits for it and nobody reads what it prints, so it says nothing and
    exits 0. A catch-up that could not move the vault is no fault, and a later
    one, or the next session start, says why if it persists. A crash is a
    fault, and goes where every other one goes, for the next session start.
    """
    try:
        config = Config.load_if_present(_config_path(args) or default_config_path())
        if config is not None:
            vault = _vault_from(args, config)
            if vault.is_initialised():
                _, remote, branch = config.target()
                catchup.catch_up(
                    vault.root,
                    remote,
                    branch,
                    seconds=catchup.BACKGROUND_SECONDS,
                    lock_seconds=catchup.BACKGROUND_LOCK_SECONDS,
                )
    except Exception as exc:
        try:
            health.record("background catch-up", f"{type(exc).__name__}: {exc}")
        except Exception:
            pass
    return EXIT_OK


def _tool_path(event: dict) -> str:
    """The file a tool call is about, or an empty string."""
    given = event.get("tool_input")
    if not isinstance(given, dict):
        return ""
    for name in PATH_KEYS:
        value = given.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _pretool_payload(args: argparse.Namespace) -> str:
    """The design rules this file raises, or nothing at all.

    Nothing at all is the normal answer, and it has to stay cheap: this runs
    ahead of every single tool call, which is dozens of times in a session
    where the prompt hook runs a handful.
    """
    event = _hook_event()
    where = args.file or _tool_path(event)
    if not where:
        return ""
    config_path = _config_path(args) or default_config_path()
    if not args.path and not config_path.exists():
        return ""
    vault = _vault_from(args)
    if not vault.is_initialised():
        return ""
    folder = Path(event.get("cwd") or Path.cwd())
    project = repo_root(folder).name
    # Relative to the repository when it lies inside it, because a pattern like
    # `docs/*.md` is written about a project and not about a machine.
    try:
        shown = str(Path(where).resolve().relative_to(repo_root(folder).resolve()))
    except (OSError, ValueError):
        shown = where
    session = event.get("session_id")
    rules = design.rules_for(
        vault.entries(), shown, project=project, seen=seen.already(session)
    )
    if not rules:
        return ""
    text = design.block(rules, shown)
    seen.remember([design.key_for(entry) for entry in rules[: design.LIMIT]], session=session)
    return text


def _raise_out_of_time(seconds: float) -> "Callable[[int, object], None]":
    """The alarm handler for one run, which knows that run's deadline.

    It used to name the constant instead, so the two second prompt hook
    reported five, and so did every run given `--seconds`. A message about a
    deadline that states the wrong deadline is worse than no message: it sends
    the reader looking in the wrong place.
    """

    def handler(signum: int, frame: object) -> None:
        raise _OutOfTime(f"no payload within {seconds:g} seconds")

    return handler


def _hook_output(event: str, text: str) -> dict:
    """The shape both supported clients read injected context in."""
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def _session_payload(args: argparse.Namespace) -> str:
    """The text of the payload, or an empty string when there is nothing to say."""
    event = _hook_event()
    config_path = _config_path(args) or default_config_path()
    if not args.path and not config_path.exists():
        # A vault named on the command line needs no configuration: that is how
        # the hook is tried out before it is installed, and how a test runs it.
        return NO_CONFIG
    config = Config.load_if_present(config_path)
    vault = _vault_from(args, config)
    if not vault.is_initialised():
        return NO_CONFIG

    # Before anything is read: a machine that was off for a fortnight would
    # otherwise start on the vault of a fortnight ago. Only for the configured
    # vault, because the remote in the configuration belongs to that one.
    synced = None
    if config is not None and not args.path and not args.no_fetch:
        _, remote, branch = config.target()
        synced = catchup.catch_up(vault.root, remote, branch)

    where = event.get("cwd") or Path.cwd()
    folder = repo_root(Path(where)).name
    payload = _start(args, vault, folder, None if args.no_clock else now()).payload
    found = context.violations(payload)
    if found:
        # The payload did not hold what it promises. Nothing here tries to work
        # out which line to drop: the rules alone are the part that was never up
        # for cutting and the cheapest to be sure of.
        for problem in found:
            print(f"mabolo: {problem}", file=sys.stderr)
        text = context.degraded(payload)
    else:
        text = payload.text()
    # Said only when something is off. A vault that is current and hooks that
    # all ran cost nothing.
    notes = [synced.note() if synced else ""]
    _publish_reports_later(args)
    trouble = health.take()
    if trouble:
        notes.append(
            f"Mabolo had trouble since the last session: {health.summary(trouble)}. "
            "Tell the person; `mabolo reports` keeps it, `mabolo improve` can take it up."
        )
    return "\n\n".join(part for part in [*notes, text] if part)


def _hook_event() -> dict:
    """Whatever the client sent on stdin, as a dictionary.

    An empty dictionary when there is nothing to read or it is not JSON. The
    event carries the working directory, which is how a session says which
    project it is about, and a session start that refused to run without it
    would fail for every client that sends a shape this version has not seen.
    """
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        raw = sys.stdin.read()
    except (OSError, UnicodeDecodeError):
        return {}
    try:
        event = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return {}
    return event if isinstance(event, dict) else {}


def _config_path(args: argparse.Namespace) -> Path | None:
    """The configuration a command was pointed at, or None for the default one.

    One expression rather than thirteen copies of it. Thirteen is how a flag
    ends up working for every command but the one somebody forgot.
    """
    return Path(args.config).expanduser() if getattr(args, "config", None) else None


def _setup(args: argparse.Namespace) -> tuple[Config | None, Vault]:
    """The configuration and the vault a command works with, read once.

    Five commands loaded the configuration themselves and then called
    `_vault_from`, which loaded it again: twice the file, twice the parse, and
    two objects that a concurrent write could make disagree.
    """
    config = Config.load_if_present(_config_path(args))
    return config, _vault_from(args, config)


def _vault_from(args: argparse.Namespace, config: Config | None = None) -> Vault:
    """The vault a command was pointed at, from the argument or the configuration."""
    config = config if config is not None else Config.load_if_present(_config_path(args))
    areas = tuple(config.areas) if config else FIXED_AREAS
    root = Path(args.path).expanduser() if args.path else (config.vault if config else None)
    if root is None:
        raise MaboloError("no vault given and no configuration found. Run `mabolo init` first.")
    if not root.is_dir():
        raise MaboloError(f"{root} is not a folder")
    return Vault(root, areas=areas)


def cmd_eval(args: argparse.Namespace) -> int:
    """Run the question set against the vault and say what moved.

    Exit 1 covers three different disappointments, and the output distinguishes
    them: a case failed, a case got worse than the baseline, or there were no
    cases at all. The last one is the reason this does not exit 0 on an empty
    folder: "measured nothing" printed above a green exit code is exactly the
    kind of quiet success this whole tool exists to prevent.
    """
    config, vault = _setup(args)
    if args.save_baseline and args.case:
        # The baseline is written from the run, so a run over a subset would
        # replace the whole file with that subset. Every other case would then
        # be "new" on the next run, which is not a failure, and the gate would
        # be disarmed by the most natural way to accept one change.
        raise MaboloError(
            "--save-baseline writes the whole set, so it cannot be combined with --case. "
            "Run it once without --case when the full run is the line you want to hold."
        )
    store = evaluate.EvalStore(vault)
    cases = store.cases()
    if args.case:
        cases = evaluate.select(cases, args.case)
    language = vault.declared_language()
    # Read once and handed to both. The index is a reduced view built for
    # searching, and the design tier needs the fields it leaves out.
    entries = vault.entries()

    with Index.build(entries, language=language) as index:
        if not cases:
            print(f"no cases in {vault.eval_dir}, so nothing was measured")
            print(f"The vault holds {len(index)} entries. A case is one YAML file, see docs/eval.md.")
            return EXIT_FINDINGS

        result = evaluate.run(index, cases, vault.notes(), entries)
        # Not read when it is about to be replaced. `--save-baseline` is the way
        # out of a baseline this version cannot read or that was measured in
        # another language, so it must not be the command that trips over one.
        baseline = None if args.no_baseline or args.save_baseline else store.read_baseline()
        note = None
        if baseline is not None:
            baseline.check_language(language)
            baseline.check_seats()
            note = baseline.policy_note()
        changes = evaluate.compare(baseline, result, subset=bool(args.case))
        print(evaluate.render(result, changes))
        if note:
            # Above nothing and below everything: it qualifies the comparison
            # that was just printed, so it is read after it and not instead.
            print(f"note  {note}")

        if args.explain:
            print()
            for item in result.results:
                _explain(index, item)

        if args.save_baseline:
            # Through the same door as every other change to the vault. Saving
            # it by hand is what left the one commit in this history that
            # `doctor` reports, and it reports it for good.
            actor, remote, branch = (
                config.target() if config else (default_actor(), None, None)
            )
            written = write.apply(
                vault.root,
                [store.baseline_change(result, language)],
                f"eval baseline under selection policy {context.POLICY}, "
                f"{len(result.measured)} cases",
                actor=actor,
                kind="baseline",
                remote=remote,
                branch=branch,
            )
            print(f"\n{store.baseline_path}, {len(result.measured)} cases, "
                  f"language {language}: {written.message}")
            if not written.ok:
                return EXIT_FINDINGS
            return EXIT_OK if result.ok else EXIT_FINDINGS

        if baseline is None and not args.no_baseline:
            print(f"\nno baseline yet. `mabolo eval --save-baseline` writes {store.baseline_path}.")
        if not result.ok or any(c.is_worse for c in changes):
            return EXIT_FINDINGS
        return EXIT_OK


def _explain(index: Index, result: evaluate.Result) -> None:
    """Everything the ranking used for one case, so a number can be argued with.

    Every line comes from what the search itself produced. Rebuilding the query
    here and re-deriving the name evidence was a second copy of the rule, and a
    second copy explains something other than what happened.
    """
    case = result.case
    print(f"{case.id}  ({case.tier})")
    print(f"  {'state' if case.tier == 'hint' else 'query'}   {case.trigger}")
    if not result.measured:
        print(f"  skipped {result.reasons[0] if result.reasons else 'not measured'}")
        print()
        return
    if case.tier == "hint":
        _explain_hint(index, result)
        return
    parsed = result.query
    print(f"  stems   {', '.join(parsed.stems) or 'none'}")
    if parsed.phrases:
        print(f"  phrases {', '.join(parsed.phrases)}")
    named = sorted(index.names_in(parsed))
    print(f"  names   {', '.join(named) or 'none of the query is a name this vault knows'}")
    expected = {d.name for d in (index.resolve_entry(w) for w in case.entries) if d is not None}
    if not result.hits:
        print("  result  nothing, the relevance floor turned every candidate away")
    for hit in result.hits:
        wanted = " <-- expected" if hit.name in expected else ""
        evidence = ", ".join(hit.matched) or f"named as {', '.join(hit.named)}"
        print(f"  {hit.rank}.      {hit.name}  score {hit.score:.3f}  matched {evidence}{wanted}")
    print(f"  cost    about {result.cost} tokens for a preview of those, estimated")
    print()


def _explain_hint(index: Index, result: evaluate.Result) -> None:
    """The session index a hint case was judged against, line by line.

    Printed from the payload the run produced rather than from a second build
    of it, for the same reason the search explains itself from its own result.
    """
    case = result.case
    payload = result.payload
    if payload is None:
        print("  result  no session index was built")
        print()
        return
    expected = {n for n, _ in (evaluate.resolve_expected(index, w) for w in case.in_payload)}
    unwanted = {n for n, _ in (evaluate.resolve_expected(index, w) for w in case.not_in_payload)}
    if not payload.shown:
        print("  result  the session index is empty")
    for position, line in enumerate(payload.shown, start=1):
        mark = " <-- expected" if line.name in expected else ""
        mark = " <-- should not be here" if line.name in unwanted else mark
        print(f"  {position}.      {line.name}  ({line.area}, {line.reason}){mark}")
    for wanted in sorted(expected - set(payload.names)):
        named = " (named only)" if wanted in {line.name for line in payload.named} else ""
        print(f"  --      {wanted}  is not in the index{named}")
    print(
        f"  named   {len(payload.named)} of {payload.total} entries, by name and nothing more"
    )
    print(f"  omitted {payload.omitted} of {payload.total} entries, {payload.cut} cut by the budget")
    print(f"  cost    about {result.cost} tokens for the whole payload, estimated")
    print()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mabolo",
        description="A memory for coding agents: Markdown and Git, with a person in front of every write.",
    )
    parser.add_argument("--version", action="version", version=f"mabolo {__version__}")
    parser.add_argument("--config", help="path to the configuration file")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="create a vault and a configuration")
    init.add_argument("--vault", help="where the vault lives")
    init.add_argument("--actor", help="who approves entries, as human:<id>")
    init.add_argument("--remote", help="Git remote for syncing, empty for a local vault")
    init.add_argument(
        "--language",
        help="the language a new vault is written in, as a short code; default from the locale",
    )
    init.add_argument("--no-git", action="store_true", help="do not create a Git repository")
    init.add_argument("-y", "--yes", action="store_true", help="take the prepared answers, ask nothing")
    init.add_argument("--dry-run", action="store_true", help="print the plan and stop")
    init.add_argument(
        "--rewire",
        action="store_true",
        help="replace a client entry of ours that says something else",
    )
    init.add_argument(
        "--no-clients",
        action="store_true",
        help="create the vault and the configuration, and wire up no client",
    )
    init.set_defaults(func=cmd_init)

    validate = sub.add_parser("validate", help="check a vault against the schema")
    validate.add_argument("path", nargs="?", help="the vault, default is the configured one")
    validate.add_argument("--errors-only", action="store_true", help="hide warnings")
    validate.set_defaults(func=cmd_validate)

    measure = sub.add_parser("eval", help="run the question set against the vault")
    measure.add_argument("path", nargs="?", help="the vault, default is the configured one")
    measure.add_argument("--case", action="append", help="run only this case, repeatable")
    measure.add_argument("--explain", action="store_true", help="show stems, ranks and scores")
    measure.add_argument(
        "--save-baseline", action="store_true", help="write this run as the baseline to compare against"
    )
    measure.add_argument(
        "--no-baseline", action="store_true", help="report the run without comparing it"
    )
    measure.set_defaults(func=cmd_eval)

    shown = sub.add_parser("context", help="print what a session would start with")
    shown.add_argument("path", nargs="?", help="the vault, default is the configured one")
    shown.add_argument(
        "--project", help="the project the session is about, default is the folder you are in"
    )
    shown.add_argument(
        "--no-project", action="store_true", help="build the payload for no project at all"
    )
    shown.add_argument("--host", help="the machine, default is the one this runs on")
    shown.add_argument("--no-host", action="store_true", help="build the payload for no machine")
    shown.add_argument("--as-of", help="the moment the session starts at, default is now")
    shown.add_argument(
        "--no-clock",
        action="store_true",
        help="do not read the clock, so nothing counts as recent",
    )
    shown.add_argument(
        "--budget",
        type=int,
        default=context.DEFAULT_TARGET_TOKENS,
        help=f"what the payload should cost, in tokens, default {context.DEFAULT_TARGET_TOKENS}",
    )
    shown.add_argument(
        "--why-not",
        action="store_true",
        help="for every entry without a line of its own, the first reason why",
    )
    shown.add_argument(
        "--project-budget",
        type=int,
        default=context.DEFAULT_PROJECT_TOKENS,
        help=f"what the journal block may cost, default {context.DEFAULT_PROJECT_TOKENS}",
    )
    shown.set_defaults(func=cmd_context)

    hook = sub.add_parser("hook", help="what a client's hook calls")
    events = hook.add_subparsers(dest="event", required=True)
    start = events.add_parser("session-start", help="print the payload a session starts with")
    start.add_argument("path", nargs="?", help="the vault, default is the configured one")
    start.add_argument("--project", help="the project, default is the folder the session is in")
    start.add_argument("--no-project", action="store_true", help="no project at all")
    start.add_argument("--host", help="the machine, default is the one this runs on")
    start.add_argument("--no-host", action="store_true", help="no machine at all")
    start.add_argument(
        "--no-clock", action="store_true", help="do not read the clock, so nothing counts as recent"
    )
    start.add_argument(
        "--no-fetch", action="store_true", help="do not catch up with the remote first"
    )
    start.add_argument("--budget", type=int, default=context.DEFAULT_TARGET_TOKENS, help="map budget")
    start.add_argument(
        "--project-budget", type=int, default=context.DEFAULT_PROJECT_TOKENS, help="journal budget"
    )
    start.add_argument(
        "--seconds",
        type=float,
        default=HOOK_SECONDS,
        help=f"give up after this long, default {HOOK_SECONDS}",
    )
    start.set_defaults(func=cmd_hook_session_start)

    prompt = events.add_parser("prompt", help="offer what a prompt should have known")
    prompt.add_argument("path", nargs="?", help="the vault, default is the configured one")
    prompt.add_argument("--prompt", help="the prompt, default is the one on stdin")
    prompt.add_argument(
        "--seconds",
        type=float,
        default=PROMPT_SECONDS,
        help=f"give up after this long, default {PROMPT_SECONDS}",
    )
    prompt.add_argument(
        "--no-fetch",
        action="store_true",
        help="do not start a catch-up with the remote in the background",
    )
    prompt.add_argument(
        "--no-record",
        action="store_true",
        help="do not write the prompt down, and give up verifying quotes against it",
    )
    prompt.set_defaults(func=cmd_hook_prompt)

    later = events.add_parser(
        "catch-up", help="bring the vault forward to the remote, quietly; the prompt hook starts it"
    )
    later.set_defaults(func=cmd_hook_catch_up, path=None)

    touched = events.add_parser("pretool", help="the rules about the file a tool is opening")
    touched.add_argument("path", nargs="?", help="the vault, default is the configured one")
    touched.add_argument("--file", help="the file being touched, default is the one in the event")
    touched.add_argument(
        "--seconds",
        type=float,
        default=PROMPT_SECONDS,
        help=f"give up after this long, default {PROMPT_SECONDS}",
    )
    touched.set_defaults(func=cmd_hook_pretool)

    mine = sub.add_parser("extract", help="mine the prompts for sentences worth keeping")
    mine.add_argument("path", nargs="?", help="the vault, default is the configured one")
    mine.add_argument("--session", help="one session's notes, default is every recent one")
    mine.add_argument(
        "--hours",
        type=int,
        default=consent.WINDOW_HOURS,
        help=f"how far back to read, default {consent.WINDOW_HOURS}",
    )
    mine.set_defaults(func=cmd_extract)

    checkup = sub.add_parser("doctor", help="whether the machinery is sound")
    checkup.add_argument("path", nargs="?", help="the vault, default is the configured one")
    checkup.set_defaults(func=cmd_doctor)

    away = sub.add_parser("uninstall", help="take Mabolo out of the clients, keep the vault")
    away.add_argument("--dry-run", action="store_true", help="print the plan and stop")
    away.add_argument("-y", "--yes", action="store_true", help="do not ask")
    away.set_defaults(func=cmd_uninstall)

    tidy = sub.add_parser("lint", help="whether the content has gone stale or tangled")
    tidy.add_argument("path", nargs="?", help="the vault, default is the configured one")
    tidy.add_argument("--as-of", help="the moment to judge ages against, default is now")
    tidy.set_defaults(func=cmd_lint)

    undo = sub.add_parser("revert", help="undo one commit, as a commit of its own")
    undo.add_argument("commit", help="the commit to undo")
    undo.add_argument("--path", dest="path", help="the vault, default is the configured one")
    undo.add_argument("--dry-run", action="store_true", help="print the plan and stop")
    undo.set_defaults(func=cmd_revert)

    again = sub.add_parser("reindex", help="rebuild indexes that no longer match their entries")
    again.add_argument("path", nargs="?", help="the vault, default is the configured one")
    again.add_argument("--dry-run", action="store_true", help="print what is stale and stop")
    again.set_defaults(func=cmd_reindex)

    shift = sub.add_parser("move-area", help="rename an area, and readdress what pointed into it")
    shift.add_argument("old", help="the area as it is called now, for example project/atlas")
    shift.add_argument("new", help="what it should be called, for example project/beacon")
    shift.add_argument("--path", dest="path", help="the vault, default is the configured one")
    shift.add_argument("--dry-run", action="store_true", help="print the plan and stop")
    shift.set_defaults(func=cmd_move_area)

    back = sub.add_parser("recover", help="put files back, or push what this clone has")
    kinds = back.add_subparsers(dest="what", required=True)
    files = kinds.add_parser("files", help="rewrite named files from the last commit")
    files.add_argument("files", nargs="+", help="paths inside the vault")
    files.add_argument("--path", dest="path", help="the vault, default is the configured one")
    files.add_argument("--dry-run", action="store_true", help="print the plan and stop")
    files.set_defaults(func=cmd_recover, what="files")
    sending = kinds.add_parser("push", help="send commits the remote does not have")
    sending.add_argument("--path", dest="path", help="the vault, default is the configured one")
    sending.add_argument("--remote", default="origin", help="the remote, default origin")
    sending.add_argument("--branch", help="the branch, default the configured one")
    sending.set_defaults(func=cmd_recover, what="push")

    waiting = sub.add_parser("inbox", help="what automation suggested, and your answer")
    waiting.add_argument(
        "verdicts",
        nargs="*",
        help="pairs of id and yes or no, for example a3f2 yes 7c01 no",
    )
    waiting.add_argument("--path", dest="path", help="the vault, default is the configured one")
    waiting.set_defaults(func=cmd_inbox)

    why = sub.add_parser("why", help="where one entry came from, and what it rests on")
    why.add_argument("entry", help="the entry's name, or one of its aliases")
    why.add_argument("path", nargs="?", help="the vault, default is the configured one")
    why.set_defaults(func=cmd_why)

    trouble = sub.add_parser("reports", help="what went wrong with Mabolo itself, on this machine")
    trouble.add_argument("--all", action="store_true", help="the settled problems as well")
    trouble.add_argument("--close", metavar="ID", help="settle a problem by hand")
    trouble.add_argument("--note", help="why, with --close")
    trouble.add_argument("--local", action="store_true", help="this machine only, without the other machines")
    trouble.add_argument("--sync", action="store_true", help="publish and fetch, quietly, and print nothing")
    trouble.set_defaults(func=cmd_reports)

    better = sub.add_parser("improve", help="let an agent fix one reported problem, and push it if it holds")
    better.add_argument("--repo", help="Mabolo's own checkout, default is the current directory")
    better.add_argument("--problem", metavar="ID", help="the problem to take, default is the most frequent")
    better.add_argument("--model", default=improve.DEFAULT_MODEL, help="the model the agent runs on")
    better.add_argument("--dry-run", action="store_true", help="print what the agent would be told, and stop")
    better.add_argument("--no-install", action="store_true", help="do not reinstall after a push")
    better.set_defaults(func=cmd_improve)

    serve = sub.add_parser("serve", help="run the MCP server a client talks to")
    serve.add_argument("path", nargs="?", help="the vault, default is the configured one")
    serve.add_argument(
        "--read-only",
        action="store_true",
        help="offer only the reading tools, which is what an unattended agent gets",
    )
    serve.add_argument("--session", help="the session id, when the client knows one")
    serve.set_defaults(func=cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except MaboloError as exc:
        print(f"mabolo: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except OSError as exc:
        # A missing permission or a full disk is the user's situation, not a bug
        # in this program, so it reads as a sentence and exits like one.
        where = f"{exc.filename}: " if getattr(exc, "filename", None) else ""
        print(f"mabolo: {where}{exc.strerror or exc}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        print("\nstopped", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
