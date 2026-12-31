# FnWave Skills

Agent Skills for connecting **OpenAI Codex**, **Claude Code**, **Gemini CLI**, and **Antigravity** to your locally running **FnWave** sound-library engine.

## What It Does

- **Parallel Multi-Query Smart Search**: One sound intent can fan out into your primary query plus multiple complementary Smart Search queries simultaneously (`FnWave AI` local query expansion + `CLAP` semantic audio matching + `UCS` scoring).
- **Deterministic `5 + 10 = 15` Candidate Fusion**:
  - Extracts the **Top 5** highest-scoring **Ordinary Search** results (`--ordinary-top 5`, with optional `--ordinary-percent`),
  - Pools all parallel **Smart Search** runs (automatically waiting for `refining == false`) and extracts the **Top 10** highest-scoring results (`--smart-top 10`),
  - Deduplicates cross-channel hits (marking dual hits as `ordinary+smart`) and backfills to a clean **15-candidate shortlist** so Codex / Claude / Gemini can reason over the metadata and choose the best sound for the scene.
- **Multi-Slot Batch Mode**: Search multiple distinct sound layers for a scene in one command, returning an independent 15-candidate shortlist per slot.
- **Zero Python Dependencies**: Uses Python 3.9+ standard library only, connecting read-only to your local FnWave loopback Agent Bridge (`127.0.0.1`).

## Privacy & Security

- All audio indexing, query expansion, and semantic audio matching happen **locally on your machine** inside FnWave.
- FnWave issues a dedicated **read-only search token** (`sound-search:read`) that cannot delete databases, modify files, change settings, or trigger DAW writes.
- Audio files are **never uploaded**; only the text metadata of the 15 shortlisted candidates (filename, path, duration, UCS category, tags, description, scores) is returned to the AI agent you invoke.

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

## Quick CLI Verification

With your local FnWave app running:

```bash
python skills/fnwave-sound-search/scripts/fnwave_search.py status
python skills/fnwave-sound-search/scripts/fnwave_search.py search \
  -q "重型金属门关闭" \
  -s "heavy sci-fi metal door slam close" \
  -s "hydraulic pneumatic air hiss release" \
  --format markdown
```

## License

MIT
