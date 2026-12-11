# mcp-observe (Rust). 쿠버네티스·Prometheus·Loki 읽기 전용 MCP 서버.
# 빌드는 --locked (Cargo.lock 그대로), 실행 이미지는 distroless nonroot (셸·패키지 관리자 없음)
FROM rust:1.95-trixie AS build
WORKDIR /src
# 의존성만 먼저 빌드해 층을 캐시한다 (소스만 바뀌면 아래 두 번째 빌드만 다시 돈다)
COPY Cargo.toml Cargo.lock ./
RUN mkdir src && echo 'fn main() {}' > src/main.rs && cargo build --release --locked && rm -rf src
COPY src ./src
RUN touch src/main.rs && cargo build --release --locked

FROM gcr.io/distroless/cc-debian13:nonroot
COPY --from=build /src/target/release/mcp-observe /usr/local/bin/mcp-observe
USER 65532:65532
EXPOSE 8080 9090
ENTRYPOINT ["/usr/local/bin/mcp-observe"]
