# Skills - progressive-disclosure capability packs

Status: active (April 2026).
Applies to: all CLI adapters spawned by Bernstein.

## Motivation

Loading the full ``templates/roles/<role>/system_prompt.md`` into every
agent spawn pays the token bill on every retry and fork, whether or
not the agent exercises the deep guidance. Across 17 roles the bodies
average ~40 lines each.

A capability pack is a directory with ``SKILL.md`` (YAML frontmatter +
markdown body) and optional ``references/``, ``scripts/``, ``assets/``
siblings. The resolver injects only an index (``name + description``
per skill) into the system prompt; agents pull the full body on demand
via ``load_skill`` when they decide a capability is relevant.

## Directory layout

```
templates/
  roles/                # legacy bodies (kept for backwards compat)
    backend/
      system_prompt.md
      task_prompt.md
      config.yaml
    …
  skills/               # new skill packs
    backend/
      SKILL.md
      references/
        python-conventions.md
        test-patterns.md
        error-handling.md
      scripts/
        lint.sh
    qa/
      SKILL.md
      references/
        test-strategy.md
        edge-cases.md
    …
```

Empty buckets (``references/``, ``scripts/``, ``assets/``) are omitted -
the manifest's corresponding field is just an empty list.

## ``SKILL.md`` format

```markdown
---
name: backend
description: Python server code, APIs, async, strict typing.
trigger_keywords: [python, backend, async, pyright]
references:
  - python-conventions.md
  - test-patterns.md
  - error-handling.md
scripts:
  - lint.sh
---

# Backend Engineering Skill

You are a backend engineer…
```

Descriptions stay terse (one line) because the full index ships in every
spawn's system prompt. Every byte multiplies by the number of agents
Bernstein launches.

### Frontmatter schema

Defined by :class:`bernstein.core.skills.SkillManifest` (Pydantic,
``extra="forbid"`` so typos fail loudly):

| field                | type          | notes                                  |
| -------------------- | ------------- | -------------------------------------- |
| ``manifest_schema``  | ``int``       | defaults to ``1``                      |
| ``name``             | ``str``       | 1-64 chars, matches ``^[a-z][a-z0-9-]*$`` |
| ``description``      | ``str``       | 20-500 chars, shown in the index       |
| ``trigger_keywords`` | ``list[str]`` | optional keyword hints                 |
| ``references``       | ``list[str]`` | files under ``<skill>/references/``    |
| ``scripts``          | ``list[str]`` | files under ``<skill>/scripts/``       |
| ``assets``           | ``list[str]`` | files under ``<skill>/assets/``        |
| ``sandbox_profile``  | ``str\|None`` | optional, same slug pattern, max 64    |
| ``version``          | ``str``       | defaults to ``"1.0.0"``                |
| ``author``           | ``str\|None`` | optional                               |

Validation failures raise
:class:`bernstein.core.skills.SkillManifestError` with the originating
path baked into the message.

## Resolution flow

``bernstein.core.planning.role_resolver.resolve_role_prompt`` is called
once per spawn. It tries three things in order:

1. **Skill pack** - ``templates/skills/<role>/SKILL.md`` exists → inject
   the compact index **plus** the matched skill body.
2. **Legacy role template** - no skill pack, but
   ``templates/roles/<role>/system_prompt.md`` exists → render via the
   existing Jinja-style engine and inject that.
3. **Fallback stub** - neither path found → ``"You are a <role> specialist."``

A role template can hold the output of a command: ``!`git log -5` `` is
replaced by what the command prints when the prompt is rendered. The command
runs on the host, without a shell, for at most 10 seconds. In a project's own
templates it runs only after ``bernstein trust``; until then the text stays as
it is and the log says so. Trust covers the project, not the content of a
template, so agent changes to ``templates/roles/`` wait for a person (see
[protected files](../operations/security-and-identity.md#protected-files)).

The resolver is cached per ``(templates_dir, skills/ mtime)`` so dev
reloads pick up edits but production spawns do not re-parse 17 manifests
on every tick.

## ``load_skill`` MCP tool

Registered by :mod:`bernstein.mcp.server` under the name ``load_skill``:

```python
async def load_skill(
    name: str | None = None,
    reference: str | None = None,
    script: str | None = None,
) -> str: ...
```

Omitting ``name`` returns the compact skill index. With a name it returns
JSON with:

- ``name`` - echoed back.
- ``body`` - the ``SKILL.md`` body.
- ``available_references`` / ``available_scripts`` - always populated.
- ``reference_content`` - the requested reference's raw text (only when
  ``reference`` was passed).
- ``script_content`` - the requested script's raw text.
- ``error`` - populated when the skill / file could not be loaded.

Every load of an existing named skill passes a ``skill_loaded`` event to
a WAL sink callback (default: an ``INFO`` log line) with
``name``, ``reference``, ``script``, ``source``, ``duration_s``, and
``error`` fields (including loads whose reference or script read failed,
which set ``error``); a name that is not found returns an error result
without emitting the event.

## Python lookups

For Python callers, ``SkillLoader`` provides:

- ``get(name: str) -> LoadedSkill`` returns the loaded skill with that name,
  raising ``SkillNotFoundError`` if the name is not loaded.
- ``has(name: str) -> bool`` returns ``True`` if the name is loaded, otherwise
  ``False``.
- ``list_all() -> list[LoadedSkill]`` returns all loaded skills in deterministic
  alphabetical order by name.

## Sources

Skills are aggregated from multiple sources into a single
:class:`SkillLoader`. Source enumeration failures and artifact registration
errors (including :class:`DuplicateSkillError`) are quarantined while other
skills load. Duplicate names across sources are never silently shadowed.

``SkillSource.iter_skills()`` returns an eager ``list[SkillArtifact]`` (possibly
empty), not a generator. There are two failure boundaries:

- **Source enumeration:** if ``iter_skills()`` raises, the whole source is
  quarantined with ``origin`` set to the source label and ``skill_name`` set to
  ``None``. The loader continues with the other sources.
- **Artifact registration:** if registering a returned artifact raises, only
  that artifact is quarantined; remaining artifacts from the same source and
  other sources can still load. For duplicate names, the first successfully
  registered definition is retained in source/artifact order. Each later
  conflicting definition produces a ``DuplicateSkillError`` record rather
  than replacing the first definition.

### In-memory failure reporting

Library callers that construct ``SkillLoader(sources=[...])`` directly can
inspect ``SkillLoader.quarantined`` after construction. It returns a tuple of
immutable ``QuarantinedSkill`` records in failure order for the current load.
Each record has these fields:

| Field | Meaning |
| --- | --- |
| ``source_name`` | Label of the source involved. |
| ``origin`` | Artifact origin, or the source label for a source enumeration failure. |
| ``skill_name`` | Name of the failing skill, or ``None`` for a source enumeration failure. |
| ``reason`` | Exception text (``str(exc)``). |
| ``error_type`` | Exception class name. |
| ``at`` | Unix timestamp of the failure (a ``float``). |

To receive each new failure as it happens, pass
``on_quarantine: Callable[[QuarantinedSkill], None]`` to the ``SkillLoader``
constructor. The callback is called once per newly quarantined entry, during
loading, after the record has been added to ``quarantined``. Callback exceptions
are caught and logged: the record remains available and other skills continue
loading even if the reporter fails.

A bare ``SkillLoader`` without a ``quarantine_store`` keeps these records only
in memory and logs failures; it does not persist disabled markers or journal
events on its own. Callers can use ``on_quarantine`` for their own reporting.
Constructing another bare loader attempts its supplied sources again.

By contrast, the configured default loader created by
``default_loader_from_templates`` supplies a persistent quarantine store. It
persists disabled markers and journals failures; quarantined entries are skipped
on later loads until explicit [re-enable](../operations/declaration-quarantine.md).
Previously persisted entries also appear in ``quarantined`` when skipped, but do
not trigger a new ``on_quarantine`` callback.

### First-party

``templates/skills/`` loaded by
:class:`bernstein.core.skills.sources.LocalDirSkillSource`.

### Plugin packs

Register a zero-arg factory under ``bernstein.skill_sources``:

```toml
[project.entry-points."bernstein.skill_sources"]
my-data-pack = "my_pack.skills:source"
```

Where ``my_pack/skills.py`` exposes:

```python
from pathlib import Path

from bernstein.core.skills import SkillSource
from bernstein.core.skills.sources import LocalDirSkillSource


def source() -> SkillSource:
    return LocalDirSkillSource(
        Path(__file__).parent / "skills",
        source_name="plugin:my-data-pack",
    )
```

:func:`bernstein.core.skills.sources.load_plugin_sources` enumerates the
group at loader construction time. Broken factories log a warning and
are skipped rather than aborting startup - a noisy third-party bug
should not take down the orchestrator.

## CLI

```
bernstein skills list                 # compact table of every skill
bernstein skills show backend         # print SKILL.md body
bernstein skills show backend --reference python-conventions.md
bernstein skills show backend --script lint.sh
```

## Observability

Every named-skill ``load_skill`` invocation emits a structured
``skill_loaded`` event (``src/bernstein/core/skills/load_skill_tool.py``).
Route it into the WAL (``src/bernstein/core/persistence/wal.py``) or derive
metrics from it to see:

- Which skills get exercised vs. sit dead.
- Whether agents converge on a small core set.
- Which references are worth keeping close and which can be retired.

Dead skills (zero loads in 30 days) become candidates for deprecation.

## Migration status

17 of 19 roles have skill packs; `data` and `adversary` fall back to legacy/stub resolution:

| role              | references                                                  | notes                          |
| ----------------- | ----------------------------------------------------------- | ------------------------------ |
| ``backend``       | python-conventions, test-patterns, error-handling + lint.sh | full split                     |
| ``qa``            | test-strategy, edge-cases                                   | full split                     |
| ``security``      | owasp-top-10, auth-checklist, secrets-handling              | full split                     |
| ``frontend``      | a11y, state-management                                      | full split                     |
| ``devops``        | ci-patterns, docker-practices                               | full split                     |
| ``architect``     | adr-template, decomposition-principles                      | full split                     |
| ``docs``          | docstring-style, doc-structure + check-links.sh             | full split                     |
| ``retrieval``     | hybrid-search, chunking                                     | full split                     |
| ``ml-engineer``   | evaluation, reproducibility                                 | full split                     |
| ``reviewer``      | review-rubric, feedback-tone                                | full split                     |
| ``manager``       | task-api, planning-rules                                    | full split                     |
| ``vp``            | pivot-evaluation, cell-decomposition                        | full split                     |
| ``prompt-engineer`` | -                                                         | body small, no references      |
| ``visionary``     | -                                                           | body is the output schema      |
| ``analyst``       | -                                                           | body is the scoring rubric     |
| ``resolver``      | -                                                           | single-purpose skill           |
| ``ci-fixer``      | -                                                           | single-purpose skill           |
| ``data``          | -                                                           | legacy/stub resolution         |
| ``adversary``     | -                                                           | legacy/stub resolution         |

Legacy ``templates/roles/<role>/system_prompt.md`` files remain on disk
for backwards compat.
