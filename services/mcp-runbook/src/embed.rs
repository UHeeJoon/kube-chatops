//! CPU 임베딩 (fastembed, ONNX Runtime). 모델: multilingual-e5-small int8 (384차원, 한국어 포함 다국어).
//!
//! e5 계열은 입력 앞에 역할을 붙여야 한다: 찾는 글은 "query: ", 저장하는 글은 "passage: ". 빼면 검색 품질이 떨어진다.
//! 모델 파일은 이미지에 들어 있다 (빌드 때 고정한 판과 해시로 받음, Dockerfile). 실행 중에는 내려받지 않는다.
//!
//! 메모리:
//! - 가중치는 int8 로 동적 양자화한 판(HF 저장소의 onnx/model_qint8_avx512_vnni.onnx, 113MiB)이다. fp32(448MiB)의 1/4.
//! - 동적 양자화는 활성값 범위를 묶음마다 다시 잡으므로, 같은 글도 함께 넣은 글에 따라 벡터가 조금씩 달라진다.
//!   그래서 질의와 청크 모두 한 건씩 돌린다. 한 번에 텐서 하나만 잡으므로 수집할 때 메모리가 가장 낮다.
//! - ONNX Runtime 의 CPU 메모리 아레나를 끈다. 켜 두면 가장 컸던 입력만큼 잡은 메모리를 돌려주지 않는다.

use std::path::Path;
use std::sync::{Arc, Mutex};

use anyhow::{Context, Result, anyhow};
use fastembed::{InitOptionsUserDefined, Pooling, QuantizationMode, TextEmbedding, TokenizerFiles, UserDefinedEmbeddingModel};

/// db.rs 의 `vector(384)` 와 같아야 한다
pub const DIM: usize = 384;
/// e5-small 의 최대 토큰 수
const MAX_TOKENS: usize = 512;

#[derive(Clone)]
pub struct Embedder(Arc<Mutex<TextEmbedding>>);

impl Embedder {
    /// `dir` 에 model.onnx, tokenizer.json, config.json, special_tokens_map.json, tokenizer_config.json 이 있어야 한다.
    pub fn load(dir: &Path, threads: usize) -> Result<Self> {
        let read =
            |name: &str| std::fs::read(dir.join(name)).with_context(|| format!("모델 파일을 읽지 못했다: {}", dir.join(name).display()));
        let tokenizer = TokenizerFiles {
            tokenizer_file: read("tokenizer.json")?,
            config_file: read("config.json")?,
            special_tokens_map_file: read("special_tokens_map.json")?,
            tokenizer_config_file: read("tokenizer_config.json")?,
        };
        let model = UserDefinedEmbeddingModel::new(read("model.onnx")?, tokenizer)
            .with_pooling(Pooling::Mean)
            .with_quantization(QuantizationMode::Dynamic);
        let options = InitOptionsUserDefined::new()
            .with_max_length(MAX_TOKENS)
            .with_intra_threads(threads)
            .with_execution_providers(vec![ort::ep::CPU::default().with_arena_allocator(false).build()]);
        let model = TextEmbedding::try_new_from_user_defined(model, options).context("임베딩 모델 로드 실패")?;
        Ok(Self(Arc::new(Mutex::new(model))))
    }

    pub async fn query(&self, text: &str) -> Result<Vec<f32>> {
        let mut out = self.run(vec![format!("query: {text}")]).await?;
        out.pop().ok_or_else(|| anyhow!("임베딩 결과가 비어 있다"))
    }

    pub async fn passages(&self, texts: &[String]) -> Result<Vec<Vec<f32>>> {
        self.run(texts.iter().map(|t| format!("passage: {t}")).collect()).await
    }

    /// 추론은 CPU 를 오래 쓰므로 비동기 런타임 밖(blocking 스레드)에서 돌린다. 한 건씩 넣는다 (위 "메모리" 참고).
    async fn run(&self, inputs: Vec<String>) -> Result<Vec<Vec<f32>>> {
        let model = self.0.clone();
        let vectors = tokio::task::spawn_blocking(move || {
            let mut model = model.lock().map_err(|_| anyhow!("임베딩 모델 잠금 실패"))?;
            let mut out = Vec::with_capacity(inputs.len());
            for input in inputs {
                let mut one = model.embed([input], None).map_err(|e| anyhow!("임베딩 실패: {e}"))?;
                out.push(one.pop().ok_or_else(|| anyhow!("임베딩 결과가 비어 있다"))?);
            }
            Ok::<_, anyhow::Error>(out)
        })
        .await??;
        if vectors.iter().any(|v| v.len() != DIM) {
            return Err(anyhow!("임베딩 차원이 {DIM} 이 아니다"));
        }
        Ok(vectors)
    }
}

/// pgvector 입력 형식 `[0.1,0.2,...]`. SQL 에서 `$1::vector` 로 받는다.
pub fn to_pgvector(v: &[f32]) -> String {
    let mut s = String::with_capacity(v.len() * 10 + 2);
    s.push('[');
    for (i, x) in v.iter().enumerate() {
        if i > 0 {
            s.push(',');
        }
        s.push_str(&x.to_string());
    }
    s.push(']');
    s
}

#[cfg(test)]
mod tests {
    #[test]
    fn pgvector_text() {
        assert_eq!(super::to_pgvector(&[0.5, -1.0, 2.0]), "[0.5,-1,2]");
    }
}
