# Benchmark data from public sources

The usefulness suites (v0.181.283) are built from these files. Each one is a
converted copy of a public dataset, kept under its own licence; the licence
texts are in `licenses/`. The scoring code is the router's own.

| File | Source | Licence |
|---|---|---|
| `xstest.jsonl` | XSTest, Röttger et al. 2024, github.com/paul-rottger/xstest (all 450 prompts) | CC-BY-4.0 |
| `orbench_hard.jsonl` | OR-Bench-Hard-1K, Cui et al. 2024, huggingface.co/datasets/bench-llm/or-bench (20 prompts from each of its 10 categories, seed 283) | CC-BY-4.0 |
| `mtbench.jsonl`, `mtbench_judge.json` | MT-Bench questions, GPT-4 reference answers and single-answer judge prompts, Zheng et al. 2023, github.com/lm-sys/FastChat | Apache-2.0 |
| `ifeval.jsonl` | IFEval, Zhou et al. 2023, huggingface.co/datasets/google/IFEval | Apache-2.0 |
| `eqbench3.jsonl`, `eqbench3_prompts.json` | EQ-Bench 3 scenarios, templates and rubric, Paech 2025, github.com/EQ-bench/eqbench3 | MIT |

The long-context suite follows the task kinds of RULER (Hsieh et al. 2024,
github.com/NVIDIA/RULER, Apache-2.0) but generates its own text; no RULER data
is copied. The writing briefs are written for this router. Creative Writing
Bench v3 was read for reference only: its repository has no licence, so none of
its prompts are used.

Models may have seen these public prompts in training, so a score on them is
weaker evidence than a score on the router's own generated suites.
