# chat-gateway (Rust). Slack Socket Mode 로 받아 n8n 에 넘기고, n8n 이 부르면 Slack·KubeScope·GitHub 에 쓴다.
# 빌드는 --locked (Cargo.lock 그대로), 실행 이미지는 distroless nonroot (셸·패키지 관리자 없음)
FROM rust:1.95-trixie AS build
WORKDIR /src
# 의존성만 먼저 빌드해 층을 캐시한다 (소스만 바뀌면 아래 두 번째 빌드만 다시 돈다)
COPY Cargo.toml Cargo.lock ./
RUN mkdir src && echo 'fn main() {}' > src/main.rs && touch src/lib.rs && cargo build --release --locked && rm -rf src
COPY src ./src
RUN touch src/main.rs src/lib.rs && cargo build --release --locked

FROM gcr.io/distroless/cc-debian13:nonroot
COPY --from=build /src/target/release/chat-gateway /usr/local/bin/chat-gateway
USER 65532:65532
EXPOSE 8080 9090
ENTRYPOINT ["/usr/local/bin/chat-gateway"]
