# Agent catalogs

`catalogs:` in `bernstein.yaml` points the orchestrator at agent
definitions living outside the built-in role templates under
`templates/roles/`. Every entry contributes `CatalogAgent` records to a
`CatalogRegistry`; when a task's role matches a loaded agent, that agent's
system prompt replaces the built-in role template for that spawn except for
`manager`, which keeps its built-in prompt (see
[role_model_policy](CONFIG.md#role_model_policy-per-role-agent-configuration)
for the adapter/model side of per-role configuration - catalogs control the
*prompt*, not the CLI/model).

## Catalog types

| `type` | Reads | Produces a matchable agent from |
|---|---|---|
| `agency` | Agency-format Markdown (`msitarzewski/agency-agents` layout: one file per agent, division subdirectories) | every parsed file |
| `generic` | A directory of YAML files (configurable `field_map`) and/or `SKILL.md` files | `SKILL.md` files only - plain YAML entries carry no system-prompt field, so they remain metadata-only (role listings, not spawnable prompts) |
| `plugin` | The Claude Code plugin/subagent layout | every parsed `.md` agent definition |

```yaml
catalogs:
  - name: local-specialists
    type: plugin
    path: ./agent-catalog
    priority: 60          # catalog entry priority; default 50
    enabled: true          # default true
```

Multiple entries are allowed; enabled entries are loaded in descending
catalog `priority` order. Generic skill agents inherit their entry’s priority
for matching. Plugin agents use a matching priority of 100. The matcher
compares loaded agents as described below. An entry with `enabled: false`
is parsed but never loaded.

The raw loader (`_parse_catalog_entry` in `src/bernstein/agents/catalog.py`)
requires an explicit `type` and defaults an omitted `priority` to 50, as
shown above. The separate `CatalogEntry` validation model in
`src/bernstein/core/config/config_schema.py` supplies `type: agency` and
`priority: 100` when those fields are omitted while constructing the model.
These are defaults at different parsing entry points; the model defaults
do not change the raw loader's requirements.

## The `plugin` catalog type

Point `path` at a project, an installed plugin directory or a collection of
local plugins.

- Standalone `.claude/agents/*.md` files.
- `agents/*.md` at the configured directory when it contains
  `.claude-plugin/plugin.json`.
- `plugins/<name>/agents/<agent>.md` files under each plugin directory.
- An optional `.claude-plugin/marketplace.json` index. When present and
  valid, it scopes discovery to the plugins it lists (`{"plugins": [{"name":
  "my-plugin"}]}`); when absent or malformed, discovery falls back to
  scanning every `plugins/*` directory, so one broken index cannot blind
  the loader to agents already on disk.

Each `.md` file is YAML frontmatter followed by a Markdown body used
verbatim as the system prompt:

```markdown
---
name: Security Reviewer
description: Audits pull requests for security vulnerabilities.
model: opus
tools: [ruff, mypy, semgrep]
---

You are the Security Reviewer agent. Audit every diff for injection,
auth bypass, and secret leakage before it merges.
```

| Field | Required | Notes |
|---|---|---|
| `name` | yes | Display name; also the source of the catalog id (`plugin:<slug>`). |
| `description` | yes | Used for fuzzy/affine role matching against a task description. |
| `model` | no | Preserved on the loaded `CatalogAgent`, empty string when absent. |
| `tools` | no | YAML list of strings or a comma-separated Claude Code string. Entries become a "Preferred tools" hint when the agent matches. |

A string such as `tools: Agent(worker, researcher), Read` has two entries.
Bernstein preserves commas inside tool specifiers and uses the entries as
prompt hints. Tool authorization follows the active adapter policy.

There is no `role` field in this frontmatter (Claude Code's own subagent
format has no such concept): the Bernstein role is inferred from `name` +
`description` against the canonical role vocabulary (`backend`, `qa`,
`security`, and so on), falling back to `backend` when nothing matches.

Malformed input - an unterminated frontmatter fence, invalid YAML, a
missing `name`/`description`, an invalid `tools` value,
an empty body, a `marketplace.json` that isn't valid JSON - is never a
silent skip. Every failure is collected as a named error (file path +
reason) and logged as a warning; agents that parsed cleanly still load.

## Source resolution (`source_kind`)

By default a `generic`/`plugin` entry's `path` is read directly, exactly as
before this field existed. Setting `source_kind` routes resolution through
the same source-kind vocabulary the
[skill catalog](skills-catalog.md#catalog-sources) already uses:

```yaml
catalogs:
  - name: local-specialists
    type: plugin
    path: ./agent-catalog
    source_kind: directory
  - name: local-reviewer
    type: plugin
    path: ./reviewer.md
    source_kind: file
```

`source_kind: file`/`directory` resolve immediately against local disk.
For a plugin entry, a file source loads the single Markdown agent definition
at the configured path.
`github`/`git`/`npm` are valid configuration - the schema accepts them -
but resolution is not implemented yet: loading such an entry logs a
warning containing the reason (`catalog source kind 'github' is not
implemented yet ... remote agent-catalog sources are tracked in #3973`)
and that one entry contributes no agents; other entries are unaffected.
Remote resolution (digest pinning, a lockfile, signature verification -
the same provenance discipline the skill catalog already ships) is
tracked separately.

## How a match reaches a spawned prompt

`catalogs:` entries are parsed into a `CatalogRegistry` at seed-config load
time. The orchestrator then loads every enabled `generic`/`plugin` entry's
agents into the registry's matchable pool before handing the registry to
the spawner - the same registry a task's `role` is matched against on
every spawn. A match's `system_prompt` replaces the built-in role template
for that task, except for the `manager` role, which keeps the built-in
prompt. A `tools` list, when present, is appended to the catalog prompt
as a "Preferred tools" hint.

## How loaded agents are matched

Catalog load order and task matching are separate steps. Once loaded, a task
is matched against the agents as follows:

- **Exact role first.** If one or more loaded agents have the requested role,
  only those agents are considered. If none of them declare capabilities,
  the agent with the lowest numeric matching `priority` is selected. If any
  exact-role candidate declares capabilities, the description must contain
  at least one whitespace-delimited token longer than three characters. The
  score then uses both those tokens and substring matches in the full
  lowercased description. For example, `api` can match `Build API`. The best
  candidate must meet the minimum score. The lower numeric `priority`
  breaks ties. If the task has no usable
  keywords or no candidate meets the threshold, there is no match. An exact
  role with declared capabilities but inadequate overlap does not trigger a
  search among related roles.
- **Related roles only if there is no exact-role agent.** With usable task
  keywords, the matcher considers only roles listed as affine to the requested
  role (for example, `backend` and `architect`). It ranks eligible agents by
  capability and description keyword overlap, with a role-affinity bonus, then
  breaks score ties by the lower numeric `priority`. It requires a minimum
  composite score. No qualifying candidate means no match.
- **Built-in prompt on no match.** When matching returns no agent, including
  when no agents are loaded, the spawner keeps the built-in role template.
  A match with a system prompt replaces the template for roles other than
  `manager`.

For example, suppose two loaded `backend` agents have these capabilities:

| Agent | Capabilities | Matching priority |
|---|---|---:|
| `ApiBuilder` | `rest`, `api`, `service` | 70 |
| `DataSpecialist` | `database`, `queries` | 20 |

For “Build a REST API service,” `ApiBuilder` wins on capability overlap even
though its priority number is higher. If their capability scores were tied,
`DataSpecialist` would win because its numeric priority is lower. If neither
agent declared capabilities, `DataSpecialist` would be selected by that
priority alone.

A registry built from an empty (or absent) `catalogs:` config is
unaffected: no `generic`/`plugin` entries means nothing to load, and the
built-in role templates keep working exactly as before.
