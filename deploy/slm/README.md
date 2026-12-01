# StockSage small language model (Module D)

The assistant's language model runs locally in [llama.cpp](https://github.com/ggml-org/llama.cpp)'s
`llama-server`, which exposes an OpenAI-compatible API with tool calling. Everything here is free
and runs offline.

## Setup (once)

Files live outside the repository, in `%USERPROFILE%\slm`:

| Item | Source | Size |
|---|---|---|
| `llama.cpp\` | llama.cpp release **b12627**: `llama-b12627-bin-win-cuda-12.4-x64.zip` + `cudart-llama-bin-win-cuda-12.4-x64.zip` | ~0.6 GB |
| `models\Qwen3.5-2B-Q4_K_M.gguf` | `unsloth/Qwen3.5-2B-GGUF` (base model `Qwen/Qwen3.5-2B`, Apache 2.0) | 1.3 GB |
| `models\Qwen3.5-4B-Q4_K_M.gguf` | `unsloth/Qwen3.5-4B-GGUF` (base model `Qwen/Qwen3.5-4B`, Apache 2.0) | 2.7 GB |

## Run

```powershell
deploy\slm\start-slm.bat                                   # 2B, fully on the GPU
deploy\slm\start-slm.bat Qwen3.5-4B-Q4_K_M.gguf 24         # 4B, partly on the GPU
```

The backend talks to it through `ASSISTANT_LLM_URL` (default `http://127.0.0.1:8081/v1`) and
`ASSISTANT_MODEL` (default `stocksage-slm`, the alias set by the script). Check it with
`GET /api/assistant/status`, then ask questions with `POST /api/assistant/chat`.

## Fine-tuned model (Module D, step 6)

Training runs on a free Kaggle GPU; the local 4 GB GPU is only used to serve the result.

1. `python -m research.assistant_model package`: writes `dist/kaggle/stocksage-assistant-sft/`
   (train, dev, tool schemas and a sha256 manifest; the test split never leaves this machine).
   Upload it as a private Kaggle dataset named `stocksage-assistant-sft`.
2. Run [research/assistant_finetune.ipynb](../../research/assistant_finetune.ipynb) on Kaggle
   (GPU T4, Internet on) once with `MODEL_SIZE = "4B"` and once with `"2B"`. It trains a 16-bit
   LoRA adapter (Unsloth advises against 4-bit QLoRA for Qwen3.5), with the loss only on the
   assistant's tool calls and answers, rendered with `enable_thinking=False` as served.
3. Download the notebook output and run `python -m research.assistant_model import <folder>`:
   it checks the data hashes, copies the GGUF to `%USERPROFILE%\slm\models\`, logs the run to
   MLflow and registers it as a candidate (`assistant-4b` / `assistant-2b`).
4. Serve it: `deploy\slm\start-slm.bat StockSage-4B-v1-Q4_K_M.gguf 24`. It becomes the champion
   only after the E5 evaluation.
