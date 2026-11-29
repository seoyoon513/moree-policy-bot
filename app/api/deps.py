"""의존성 주입(DI). 라우터는 '무엇이 필요한지'만 선언하고, 생성은 여기서 한 번만.
테스트에서는 app.dependency_overrides로 가짜 객체를 끼워 넣는다.
"""
import os
from functools import lru_cache

from fastapi import Depends, Header, HTTPException, status

from shared.config import Settings, get_settings
from app.rag.embedder import Embedder, build_embedder
from app.rag.generator import AnswerGenerator
from app.rag.retriever import Retriever
from app.rag.store import VectorStore


@lru_cache
def get_store() -> VectorStore:
    s = get_settings()
    return VectorStore(s.chroma_path, s.chroma_collection)


@lru_cache
def get_discussion_store() -> VectorStore:
    """정리 안 된 디스코드 논의 전용 컬렉션 (정책 컬렉션과 섞지 않는다, app/discussions.py)."""
    from app.discussions import collection_name
    s = get_settings()
    return VectorStore(s.chroma_path, collection_name(s))


@lru_cache
def get_embedder() -> Embedder:
    return build_embedder(get_settings())


def get_retriever(
    embedder: Embedder = Depends(get_embedder),
    store: VectorStore = Depends(get_store),
    s: Settings = Depends(get_settings),
) -> Retriever:
    if s.rerank_enabled and s.anthropic_api_key:
        return Retriever(embedder, store, min_score=s.rerank_min_score,
                         reranker=get_reranker(s.anthropic_api_key, s.rerank_model, s.rerank_min_relevance),
                         rerank_candidates=s.rerank_candidates, hybrid=s.hybrid_enabled)
    return Retriever(embedder, store, min_score=s.rag_min_score, hybrid=s.hybrid_enabled)


@lru_cache
def get_reranker(api_key: str, model: str, min_relevance: int):
    from app.rag.reranker import LLMReranker
    return LLMReranker(api_key, model, min_relevance)


@lru_cache
def _question_router(api_key: str, model: str):
    from app.rag.question_router import QuestionRouter
    return QuestionRouter(api_key, model)


def get_question_router(s: Settings = Depends(get_settings)):
    """멘션 질문 앞단 분류기. 꺼져 있거나 키가 없으면 None → 전부 정책 질문으로 처리."""
    if not (s.route_enabled and s.anthropic_api_key):
        return None
    return _question_router(s.anthropic_api_key, s.route_model)


def get_discussion_retriever(embedder: Embedder = Depends(get_embedder),
                             s: Settings = Depends(get_settings)) -> Retriever | None:
    """정책 문서에서 못 찾았을 때만 쓰는 검색기. 꺼져 있으면 None. 리랭크 설정은 정책 검색과 같게."""
    if not s.discussion_enabled:
        return None
    store = get_discussion_store()
    if s.rerank_enabled and s.anthropic_api_key:
        return Retriever(embedder, store, min_score=s.rerank_min_score,
                         reranker=get_reranker(s.anthropic_api_key, s.rerank_model, s.rerank_min_relevance),
                         rerank_candidates=s.rerank_candidates)
    return Retriever(embedder, store, min_score=s.rag_min_score)


def get_code_qa(s: Settings = Depends(get_settings)):
    """개발자용 코드 질문. 꺼져 있거나 키가 없거나 레포를 아직 못 받았으면 None (질문은 안내 문구로 끝난다)."""
    if not (s.code_enabled and s.anthropic_api_key and os.path.isdir(s.code_repo_dir())):
        return None
    from app.code_qa import CodeQA, repo_from_settings
    return CodeQA(repo_from_settings(s), s.anthropic_api_key, s.code_model or s.llm_model,
                  s.code_max_steps, s.code_max_input_tokens)


def get_generator(s: Settings = Depends(get_settings)) -> AnswerGenerator:
    if not s.anthropic_api_key:
        # 기능이 설정되지 않은 건 클라이언트 잘못이 아니므로 503
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "답변 생성이 설정되지 않았습니다 (ANTHROPIC_API_KEY 없음)")
    return AnswerGenerator(s.anthropic_api_key, s.llm_model, s.llm_max_tokens)


def require_api_key(x_api_key: str | None = Header(default=None), s: Settings = Depends(get_settings)) -> None:
    if s.api_key and x_api_key != s.api_key:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "API 키가 필요합니다 (X-API-Key 헤더)")


def require_admin(x_admin_token: str | None = Header(default=None), s: Settings = Depends(get_settings)) -> None:
    if x_admin_token != s.admin_token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "관리자 토큰이 올바르지 않습니다")
