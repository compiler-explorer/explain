# Prompt Testing

Simple framework for testing prompt changes against curated test cases.

## Quick Start

```bash
# Run all test cases with the current production prompt
uv run prompt-test run

# Run with Opus correctness review (catches factual errors)
uv run prompt-test run --review

# Run specific cases or categories
uv run prompt-test run --cases basic_loop_001 --cases basic_inline_001
uv run prompt-test run --categories loop_optimization

# Review existing results with Opus (6 reviews at a time; --concurrency to change)
uv run prompt-test review results/20250221_120000_current.json

# Compare two result files
uv run prompt-test compare results_a.json results_b.json

# List available test cases
uv run prompt-test list
```

## How It Works

1. **Test cases** live in `test_cases/*.yaml` — each has source code, compiler flags, and real assembly output
2. `prompt-test run` sends each case to the Claude API using the current prompt and saves all outputs
3. `--review` flag runs each output, with the listing the model was sent (truncated if need be), through Opus for **correctness checking** — it identifies specific factual errors rather than giving abstract scores
4. You read the outputs (and any flagged issues) and decide if they're good
5. To compare prompt changes: run once before, once after, then `prompt-test compare`

### Test Corpora

- The original cases (`default_code`, `basic_*`, `audience_*`, `complex_*`, `edge_cases`, `haiku_*`) are easy: Sonnet 5.5
  already passes about 95% of them, so they cannot separate good models from better ones.
- `hard_cases.yaml` has 32 harder cases (`hard_*` ids) across C, C++, Rust, x86-64, AArch64, RISC-V, Wasm and ARM32,
  chosen because assembly is easy to misread: jump tables, magic-number division, rotated loops, shared tails,
  landing pads in cold sections, ABI details. On these Sonnet 5.5 scores about 85% and Haiku 5.5 about 70%, which is
  enough headroom to compare models and prompts. Filter to them with `--categories` or by `--cases hard_...`.
- Poem-type cases (`explanation_type: haiku`) are generated but not reviewed: the reviewer marks every poem incorrect
  because it doesn't explain the assembly, so they never counted towards accuracy.
- `hard_wasm_sum_loop` cannot be scored: the Opus 5 reviewer's safety classifier declines to review it
  (`stop_reason: refusal`). The explainer models handle it fine.

### Realistic Cases

`realistic.yaml` (`real_*` ids, `--categories realistic`) has 12 programs of the size people really send. In production
41% of requests are over 10,000 input tokens, against 3 of the 53 older cases, so use these to judge speed and cost.

They hold only source, a Compiler Explorer compiler id and flags. The first run compiles them on godbolt.org and caches
the result in `results/asm_cache/`, so a later `review` sees the same assembly (unless you edit the case or clear the cache in between). They are sent the way the site sends a
request, which the older cases are not:

- `compilationOptions` is the full command line (`-g -o /app/output.s -masm=intel ... -O2`), not only the user's flags.
- There is no `labelDefinitions`: the site has never sent it.

### Reading the Numbers

Reviewer-judged accuracy is noisy. Two prompts that differ only in how the assembly JSON is formatted scored 81% and
90% on the same 62 hard-case reviews. Treat gaps under about 8 points as unresolved, pool near-identical configs
before comparing, and prefer 3+ runs on the hard corpus. Latency is far less noisy than accuracy.

### Correctness Review

The `--review` flag uses Claude Opus to check explanations for factual errors. Unlike generic scoring, it looks for specific issues:

- **Instruction semantics**: Is `lea` correctly described as address computation, not memory access?
- **Complexity claims**: Does it claim O(n) when it's actually O(2^n)?
- **Optimisation characterisation**: Does it correctly identify unoptimised code?
- **Register usage**: Are calling conventions right?

Each issue is flagged as an **error** (would mislead a student) or **warning** (imprecise but not wrong).

## Test Case Format

```yaml
cases:
  - id: unique_id
    category: loop_optimization
    description: "What this tests"
    audience: beginner          # or experienced
    explanation_type: assembly  # or haiku
    input:
      language: C++
      compiler: "x86-64 gcc 13.1"
      compilationOptions: ["-O2"]
      instructionSet: x86_64
      code: |
        int foo() { return 42; }
      asm:
        - text: "foo():"
        - text: "        mov     eax, 42"
          source: { line: 1 }
        - text: "        ret"
          source: { line: 1 }
```

## Enriching Test Cases

If you have test cases without assembly, the `enrich` command fetches real output from the Compiler Explorer API:

```bash
uv run prompt-test enrich -i test_cases/new_tests.yaml
```

## Directory Structure

```
prompt_testing/
├── test_cases/       # Curated test cases (YAML)
├── results/          # Saved test run outputs (JSON, gitignored)
├── ce_api/           # Compiler Explorer API client
├── runner.py         # Test runner
├── reviewer.py       # Opus correctness checker
├── cli.py            # CLI commands
├── enricher.py       # CE API enrichment
├── file_utils.py     # File I/O helpers
└── yaml_utils.py     # YAML helpers
```
