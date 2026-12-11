# mcp-runbook (Rust). 임베딩 모델(multilingual-e5-small int8)을 이미지에 넣는다 → 실행 중 외부로 나가지 않는다.
# Debian 13(trixie): 미리 빌드된 ONNX Runtime 이 glibc 2.38 이상을 요구한다 (bookworm 2.36 에서는 링크 실패)
FROM rust:1.95-trixie AS build
WORKDIR /src
# 의존성만 먼저 빌드해 층을 캐시한다 (소스만 바뀌면 아래 두 번째 빌드만 다시 돈다)
COPY Cargo.toml Cargo.lock ./
RUN mkdir src && echo 'fn main() {}' > src/main.rs && cargo build --release --locked && rm -rf src
COPY src ./src
RUN touch src/main.rs && cargo build --release --locked
# 모델: intfloat/multilingual-e5-small 의 int8 판. 저장소 커밋과 파일 해시를 고정한다 (바뀌면 빌드가 멈춘다)
ARG MODEL_REV=614241f622f53c4eeff9890bdc4f31cfecc418b3
RUN set -eu; mkdir /models; cd /models; base="https://huggingface.co/intfloat/multilingual-e5-small/resolve/$MODEL_REV/onnx"; \
    curl -fsSL --retry 3 -o model.onnx "$base/model_qint8_avx512_vnni.onnx"; \
    for f in tokenizer.json config.json special_tokens_map.json tokenizer_config.json; do curl -fsSL --retry 3 -o "$f" "$base/$f"; done; \
    printf '%s\n' \
      'dd476dd0c2514e9b9be83aeb3853fac0763e0bdf4a71645407587d77c48a2d88  model.onnx' \
      '0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39  tokenizer.json' \
      'bbb7c1333fc4b3e27fbc9cd5d2070aabcc1d4dfb99917c3633e772f97545a6b6  config.json' \
      'd05497f1da52c5e09554c0cd874037a083e1dc1b9cfd48034d1c717f1afc07a7  special_tokens_map.json' \
      'a1d6bc8734a6f635dc158508bef000f8e2e5a759c7d92f984b2c86e5ff53425b  tokenizer_config.json' \
      | sha256sum -c -
# 받은 모델로 한 번 돌려 본다 (파일이 온전한지 빌드 때 확인)
RUN MODEL_DIR=/models ./target/release/mcp-runbook check-model

FROM gcr.io/distroless/cc-debian13:nonroot
COPY --from=build /src/target/release/mcp-runbook /usr/local/bin/mcp-runbook
COPY --from=build --chown=65532:65532 /models /models
# 런북은 이미지에 넣는다. 고치면 CI 가 다시 빌드·서명·배포하고, 서버가 뜰 때 바뀐 것만 다시 수집한다
COPY runbooks /runbooks
ENV MODEL_DIR=/models RUNBOOK_DIR=/runbooks
USER 65532:65532
EXPOSE 8080 9090
ENTRYPOINT ["/usr/local/bin/mcp-runbook"]
CMD ["serve"]
