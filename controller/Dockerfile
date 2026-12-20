# zenfetch：OpenCode Zen 免费通道的 Bun 等价 TLS 传输助手（uTLS，静态二进制，
# GOAMD64=v1 兼容无 SSE4.2/AVX 的老 CPU）。构建阶段与 Python 运行时分离。
FROM golang:1.24-bookworm AS zenfetch-build
WORKDIR /src
COPY tools/zenfetch/go.mod tools/zenfetch/go.sum ./
RUN go mod download
COPY tools/zenfetch/ ./
RUN CGO_ENABLED=0 GOOS=linux GOARCH=amd64 GOAMD64=v1 go build -trimpath -ldflags="-s -w" -o /out/zenfetch .

FROM python:3.11.15-slim

WORKDIR /app

# 依赖层：仅 pyproject.toml 变化时才重新解析安装依赖（层缓存命中）
# 源码变更不会破坏此层，CI/本地重复构建均秒级命中
# 安装 wqy-microhei 中文字体（图表中文渲染需要；fonts-noto-cjk 装全量 Sans+Serif 约 130MB）
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends fonts-wqy-microhei \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml ./
# --no-compile 跳过 .pyc 预编译（省约 40MB），容器首次导入时自动补生成
RUN python3 -c "import tomllib; deps = tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']; print('\n'.join(deps))" > /tmp/deps.txt \
    && pip install --no-cache-dir --no-compile -r /tmp/deps.txt

# 源码层：只重装包本身（--no-deps 跳过依赖）
# pip wheel 走 BuildKit 缓存卷，源码反复变更也不重复下载
COPY . ./
COPY --from=zenfetch-build /out/zenfetch /usr/local/bin/zenfetch
RUN --mount=type=cache,target=/root/.cache/pip pip install --no-deps --no-compile . \
    && pip uninstall -y pip setuptools wheel

# Default command (will be overridden by docker-compose for dev)
CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "42791"]
