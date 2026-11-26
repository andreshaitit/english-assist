# ⚡ English Assist — Real-Time GPU Conversational AI Voice Assistant

Ultra-low-latency conversational AI assistant designed for real-time English speaking practice and live voice sessions. Combines **GPU-accelerated Speech-to-Text (Faster-Whisper on NVIDIA CUDA)**, **bidirectional WebSockets**, **local LLMs via Ollama**, and a reactive **React + Vite** frontend.

---

## 🏗️ Architecture & Key Features

- **🎙️ Real-Time Audio Streaming & VAD:** Captures live audio chunks and streams transcriptions with near-zero network latency over **WebSockets**.
- **🚀 GPU-Accelerated Speech-to-Text (CUDA):** Runs **Faster-Whisper** directly on local NVIDIA GPU (RTX 3070) with optimized quantization for instant speech recognition without relying on paid cloud STT APIs.
- **🧠 Local LLM Inference (Ollama):** Processes live transcripts and generates contextual conversational assistance, grammar feedback, and suggested responses in real time.
- **⚛️ Reactive Web UI (React + Vite):** Clean dark-mode dashboard built with React, featuring live transcript streaming, response suggestions, and session controls.

---

## 🛠️ Tech Stack

- **Frontend:** React, Vite, JavaScript (ES6+), WebSockets Client, CSS3
- **Backend:** Python 3.12, `websockets`, `asyncio`, Faster-Whisper (`CTranslate2` / NVIDIA CUDA), Vosk fallback
- **AI / LLM:** Ollama (Local LLMs), Faster-Whisper GPU STT
- **Platform:** Ubuntu Linux (Wayland / PulseAudio / PipeWire integration)

---

## 🚀 Quick Start

```bash
# 1. Start backend (Python 3.12 + CUDA) and frontend (Vite + React)
./start.sh
```

The Web UI will be available at `http://localhost:5173` connected to the local WebSocket server.

---

## 👨‍💻 Author

**Andrés Nicolás Haitit** — Senior Full Stack Engineer & Founder @ [Vos Academy](https://vos.academy/es)  
[LinkedIn](https://www.linkedin.com/in/andres-haitit) · [andreshaitit99@gmail.com](mailto:andreshaitit99@gmail.com)
