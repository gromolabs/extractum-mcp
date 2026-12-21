FROM python:3.12-slim AS whisper-build
RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential cmake git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 https://github.com/ggml-org/whisper.cpp /src \
    && cmake -S /src -B /src/build -DCMAKE_BUILD_TYPE=Release \
       -DBUILD_SHARED_LIBS=OFF -DWHISPER_BUILD_TESTS=OFF -DGGML_NATIVE=OFF -DGGML_AVX512=OFF \
    && cmake --build /src/build -j4 --target whisper-cli

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates libstdc++6 libgomp1 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --from=whisper-build /src/build/bin/whisper-cli /usr/local/bin/whisper-cli
RUN mkdir -p /app/models && python3 -c "import urllib.request; urllib.request.urlretrieve('https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base-q5_1.bin','/app/models/ggml-base-q5_1.bin')"
COPY server.py .
ENV EXTRACTUM_OUT=/tmp/extractum-downloads PYTHONUNBUFFERED=1
CMD ["python3", "server.py"]
