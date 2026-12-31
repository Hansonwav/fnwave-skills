# Search options and results

Run from the installed skill directory. Use a single-quoted JSON argument in PowerShell 7 or a POSIX shell. For batch, UTF-8 JSON files avoid shell quoting differences.

```sh
python scripts/fnwave_search.py status
python scripts/fnwave_search.py databases
python scripts/fnwave_search.py search -q "sci-fi UI beep" --filters '{"duration":{"max":0.5},"sampleRate":{"values":[48000]},"channels":{"values":[2]}}'
python scripts/fnwave_search.py search -q "sword draw" -s "sword unsheathe" --format markdown
python scripts/fnwave_search.py batch --spec-file requests.json
```

Example requests.json

```json
[
  {"slot":"close","query":"metal door slam","filters":{"duration":{"min":0.3,"max":4}}},
  {"slot":"rain","query":"rain on metal roof","smart_queries":["rain metal roof"]}
]
```

- Scope with `--database-ids 1 2` using actual IDs from `databases` or `--folder-prefix "D:/SFX"`. Without a scope, the App chooses the available libraries. Check for importing databases. Use `--filters` for duration in seconds, `sampleRate` in Hz, `channels`, `bitDepth`, `fileFormat` (e.g. `{"values":["wav"]}`), `ucsCatid`, `ucsCategory` or `score`. Recheck hard constraints before use.
- `--ordinary-top` and `--smart-top` set channel quotas. `--ordinary-percent 5` replaces the ordinary count with 5% of each App result snapshot, rounded up, bounded by that snapshot. It does not measure the entire corpus. `--no-backfill` returns the raw union. When both channels are requested, either may fill gaps to the target. A single enabled channel uses only its own quota.
- Use JSON for exact paths and original filenames. Markdown is a display view. `--compact` omits path, folder, note, library and summary fields. Text metadata returned to an agent may enter its model context. Keep sensitive metadata local where possible.
- `app_ranks` and `matched_queries` keep App order and score evidence for each fetched page. `channels_hit` indicates presence in the fetched pools, including lower-ranked overlaps. Inspect the ranks. Ordinary and Smart can share lexical evidence. Dual presence does not prove CLAP agreement.
- `rank` is shortlist position. `scores.final` is the representative App score (Smart when available). `ordinary` and `smart` are per-channel scores, `smart_lexical` is expansion coverage, `semantic` is CLAP similarity, `dsp` is acoustic feature alignment and `lexical` is text evidence. A missing score means unavailable. App order can include user preferences. Raw scores from different queries are not calibrated probabilities.
- `status` can be `success`, `no_matches`, `partial` or `failed`. Inspect each batch slot. Check `runs[].smart`, `semantic_hits`, `warning`, `index_coverage` and `errors`. Incomplete coverage can limit recall. A Smart request returning only a fallback or unfinished ranking is excluded. Total failure exits nonzero. Lower `--workers` if busy. `--timeout` bounds each search's refinement and retry budget.
- If discovery fails, check that a compatible FnWave is running. Development builds with Agent Bridge support enable it by default. Release builds need explicit opt-in and Pro access. Use `--bridge-file` for a trusted alternative discovery file. Explicit local sound sessions can use paired `FNWAVE_API_URL` and `FNWAVE_API_TOKEN`. Do not paste tokens in chat or print discovery files.
