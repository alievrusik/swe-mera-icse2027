# SWE-MERA Challenge Team Report — artifacts

These artifacts accompany Ruslan Aliev's ICSE 2027 Competition Track report for the SWE-MERA Challenge.

| Submission | Agent configuration | Visible ODS result |
| --- | --- | ---: |
| [V34](source/v34) | Two parallel candidate patches and a prompted JSON tie-breaker | 31/53 |
| [V35](source/v35) | Two parallel candidate patches and a schema-constrained JSON tie-breaker | 28/53 |

Both submissions use Qwen3.6-27B FP8 and two data-parallel inference replicas. V34 was selected for final evaluation. These are results from the visible 53-task ODS leaderboard. The separate 60-task private result is outside the evidence in the report.

## Package contents

- [Submission ZIPs](submissions) are the byte-for-byte competition artifacts. [SHA256SUMS](SHA256SUMS) records their hashes.
- [Browse the source for V34](source/v34) or [V35](source/v35) to inspect the agent, settings, and inference Dockerfile.
- [Judge replay summary](results/judge-replay-summary.json) reports per-run counts, verdict failures, latency, and paired changes for the two judges. The replay used 245 candidate pairs across five public runs. The archived candidates and raw trajectories are outside this release.

## Reconstruct the submission environment

1. Select and extract a submission ZIP. Its top level contains submission.yaml, custom_agent/, and inference/.
2. Use the [official SWE-MERA Challenge runner](https://github.com/MERA-Evaluation/SWE-MERA-CHALLENGE/tree/3b8e735389975e683ad8958b0359ce4d9a1555b4) and its public development tasks. The report used Harbor 0.21.0.
3. Build the inference image with inference/ as its Docker build context. The Dockerfile pins vLLM 0.31.0 and a specific [Qwen3.6-27B FP8 checkpoint revision](https://huggingface.co/Qwen/Qwen3.6-27B-FP8/tree/e89b16ebf1988b3d6befa7de50abc2d76f26eb09). The build downloads the checkpoint. The supplied command expects two supported GPUs.
4. Use the packaged custom agent with the runner and its task isolation. The server exposes the OpenAI-compatible model name qwen36-27b-chat. Per-task execution and verification use the benchmark's standard task definitions.

The public task run can be repeated with these components. The repository records the ODS leaderboard scores as observations from the competition environment.
