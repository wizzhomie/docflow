# Measuring the meaning layer with qagent

The meaning layer (`meaning.py`) asks a model *where* a value is printed and drops every
pointer it cannot verify. That is the right runtime behaviour, but it leaves no number:
how often does the model point at the right line, does the layer improve on the
deterministic parser, and would enabling it change an answer.

`tests/eval_meaning.py` answers those questions with [`qagent`](https://github.com/wizzhomie/qagent)
around the same 14 labelled cases `tests/run_eval.py` already uses. No production code
changed: the layer still ships as it is.

## What is measured

For every fixture the script builds a qagent case (`text` in, golden field values out) and
runs two agents over the same dataset:

| Run | Agent | What it is |
|---|---|---|
| `--parser` | `parse_invoice()` only | the deterministic reader, no model |
| default | parser + model pointers, merged like `meaning.apply()` | what production would answer |

Around the meaning call, three deterministic checks run (no extra model, no extra cost):

| Code | Meaning |
|---|---|
| `M1_POINTER_TEXT` | the quoted text is not on the line the model named — the pointer would be dropped silently |
| `M2_POINTER_LINE` | the line number is outside the document |
| `M3_POINTER_REUSED` | two fields point at the same line and quote |
| `M4_POINTER_DISAGREES` | the pointer reads a different value than the parser, and production trusts the pointer |

Scoring is ground truth against the golden values, with `min_field_accuracy=1.0`: a case
passes only when all seven fields are right.

## Results (14 fixtures, 2026-11-22)

| | parser alone | parser + meaning layer |
|---|---|---|
| Pass, final | 64.3% (9/14) | 64.3% (9/14) |
| False pass rate | 35.7% (5/14) | 35.7% (5/14) |
| Field accuracy (macro) | 93.9% | 93.9% |
| Pointer coverage | — | 5–7 of 7 fields per document |
| Disagreements flagged | — | 1 (`ocr-noise`) |
| Cost | $0 | $0 (Groq free tier, then the committed cassette) |
| Latency p95 | 1 ms | 28.7 s |

Three findings, in order of how much they change decisions:

1. **The layer does not improve these fixtures.** It agrees with the parser wherever the
   parser is right, so the pass rate does not move. The model's pointers alone would score
   21.4%: they are a provenance aid on top of the parser, not a second opinion that can
   replace it.
2. **It can make an answer worse, and the check says where.** On `ocr-noise` the pointer
   overrides a correct parser value for `number` with a wrong one; `M4_POINTER_DISAGREES`
   is the only thing that makes that visible, because in production the merge simply
   takes the pointer.
3. **Coverage is real but uneven.** The model resolved 5–7 of 7 fields on every document,
   including the OCR-noise and Russian-fallback ones — the mechanism works; the fixtures
   are simply too friendly for it to add value.

## What follows

- Keep `DOCFLOW_MEANING=shadow` for this profile set. `on` cannot be justified by these
  numbers: it is a wash on quality and a 28 s p95 for a public demo.
- If the layer is to earn `on`, the fixtures have to include documents where the parser
  fails on anchors — that is where a pointer can help. The QA harness is ready for them:
  add cases to `tests/document_cases.json` and rerun.
- The disagreement check is the part worth keeping in any mode: it turns "the pointer won"
  into a counted event instead of a silent override.

## Running it

```bash
python3 tests/eval_meaning.py --parser          # free baseline, no model
MEANING_REPLAY=1 python3 tests/eval_meaning.py  # the committed cassette: free, offline
MEANING_RECORD=1 python3 tests/eval_meaning.py  # live call; fills gaps in the cassette
```

The script imports qagent from `~/qagent/src`; point `QAGENT_SRC` elsewhere if the library
lives in another checkout. Reports land in `.run/meaning/` (git-ignored): JSON + Markdown
per mode plus `parser_vs_meaning.md`. The cassette, `tests/meaning_cassette.jsonl`, is
committed so the numbers are reproducible without a key.
