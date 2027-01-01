# FnWave Skills

Search a local FnWave sound library, find imported plugins, and look up DAW projects with Codex, Claude Code, Gemini CLI or another agent supporting skills. Python 3.9+ is sufficient for the command-line tools.

| Task | Access |
|---|---|
| Ordinary Search, Smart Search, batch and Find Similar | Running FnWave with the sound Agent Bridge enabled |
| Search plugins or projects | FnWave desktop control or an explicitly authorized local App API session |
| Insert a selected plugin | FnWave desktop workflow for REAPER or Ableton Live, or a confirmed REAPER App API request |
| Open a catalogued project | FnWave desktop workflow or confirmed App API request for an RPP or ALS file |

The sound bridge grants only `sound-search:read`. It can read the selected audio for a similarity search. It cannot edit the project, start a recording or browse the plugin and project catalogs. Compatible development builds normally enable sound discovery. Release support requires an enabled Agent Bridge and Pro entitlement. Installing this package does not enable new App permissions.

## Find Similar

From `skills/fnwave-sound-search`, provide one library ID, local reference file or DAW selection.

```sh
python scripts/fnwave_search.py similar 123 --mode dsp --top 10
python scripts/fnwave_search.py similar --file "door slam.wav" --database-ids 1 2
python scripts/fnwave_search.py similar --daw reaper --top 5
python scripts/fnwave_search.py similar --daw ableton --mode dsp
```

Version 0.3.0 needs an App supporting `POST /sound-library/similar/query` for these new options. The original `similar 123` hybrid lookup still works with older sound bridges. See [inputs and scores](skills/fnwave-sound-search/references/scoring-and-filters.md#find-similar).

## Text search

Start with one concise library phrase such as `metal door slam`. The default searches both channels and targets 15 distinct candidates (5 ordinary and 10 smart before backfill). Check coverage and warnings. Use a second query when a specific concept is missing. The agent decides how to evaluate and present the results.

The sound script sends queries to loopback and returns text metadata. It does not send audio to the agent. Paths and annotations can be sensitive. Use `--compact` to reduce the returned fields. The desktop workflow can also expose visible project and plugin information to the agent. Never paste a token or discovery file into a conversation.

## Install

### OpenAI Codex CLI

```bash
npx skills add Hansonwav/fnwave-skills --global
```

Or ask Codex directly with its built-in `$skill-installer`:

```text
Install the fnwave-sound-search skill from https://github.com/Hansonwav/fnwave-skills/tree/main/skills/fnwave-sound-search
```

### Claude Code

```bash
npx skills add Hansonwav/fnwave-skills --global
```

Or via Claude Code plugin marketplace:

```text
/plugin marketplace add Hansonwav/fnwave-skills
/plugin install fnwave-skills@fnwave-skills
```

### Gemini CLI / Antigravity

```bash
npx skills add Hansonwav/fnwave-skills --global
```

Or copy `skills/fnwave-sound-search/` into `~/.gemini/skills/fnwave-sound-search/` (or `.agents/skills/fnwave-sound-search/`).

## Try it

With FnWave running, try these commands from the repository root.

```sh
python skills/fnwave-sound-search/scripts/fnwave_search.py status
python skills/fnwave-sound-search/scripts/fnwave_search.py search -q "metal door slam" --compact
```

For an installed skill, run from its own folder and use `scripts/fnwave_search.py`. You can also ask the agent to find a named plugin or project in FnWave without opening it. A desktop agent can use the actual App panels. A terminal with only the sound bridge cannot perform plugin or project operations.

Read the [Smart Search guide](skills/fnwave-sound-search/references/smart-search-guide.md), [filters and results](skills/fnwave-sound-search/references/scoring-and-filters.md) and [plugin and project workflows](skills/fnwave-sound-search/references/catalogs.md).

## License

MIT
