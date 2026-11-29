"""멘션 질문 앞단 분류(5) 테스트. Claude 호출 없음 (가짜 클라이언트)."""
from types import SimpleNamespace

import anthropic
import httpx
from fastapi.testclient import TestClient

from app.api import deps
from app.api.main import app
from app.rag.question_router import CODE_GUIDE, SUMMARIZE_GUIDE, QuestionRouter
from shared.config import Settings
from test_rag_api import setup  # noqa: F401  (가짜 임베더·메모리 Chroma·가짜 답변 생성기)


class _Msgs:
    def __init__(self, data=None, error=None):
        self.data, self.error, self.kw = data, error, None

    def create(self, **kw):
        self.kw = kw
        if self.error:
            raise self.error
        content = [SimpleNamespace(type="tool_use", input=self.data)] if self.data is not None else []
        return SimpleNamespace(content=content, usage=SimpleNamespace(input_tokens=300, output_tokens=20),
                               stop_reason="tool_use")


def _router(data=None, error=None):
    msgs = _Msgs(data, error)
    return QuestionRouter("k", "claude-haiku-5-5", client=SimpleNamespace(messages=msgs)), msgs


def test_chitchat_returns_model_reply_and_usage():
    r, msgs = _router({"route": "chitchat", "reply": "고마워요! 정책 궁금한 거 있으면 불러 주세요."})
    out = r.classify("고마워 덕분에 살았다")
    assert (out.route, out.fallback) == ("chitchat", False) and out.reply.startswith("고마워요")
    assert out.usage.feature == "route" and out.usage.input_tokens == 300
    assert msgs.kw["tool_choice"] == {"type": "tool", "name": "submit_route"}


def test_summarize_and_code_use_fixed_guides():
    # 정리 요청은 안내만 한다 (쓰기는 명시적 트리거로만). 모델이 만든 문구는 쓰지 않는다
    assert _router({"route": "summarize", "reply": "정리했어요!"})[0].classify("이거 정리해줘").reply == SUMMARIZE_GUIDE
    assert _router({"route": "code"})[0].classify("북마크 API 어디 있어?").reply == CODE_GUIDE


def test_policy_has_no_reply_and_context_is_trimmed():
    r, msgs = _router({"route": "policy", "reply": "무시됨"})
    out = r.classify("그럼 비회원은?", context="A: 리뷰 사진 몇 장까지야?\n" + "x" * 5000)
    assert (out.route, out.reply) == ("policy", "")
    sent = msgs.kw["messages"][0]["content"]
    assert "메시지: 그럼 비회원은?" in sent and len(sent) < 1200  # 맥락은 끝 1000자만


def test_unreadable_or_failed_classification_falls_back_to_policy():
    out = _router({"route": "weather"})[0].classify("내일 날씨?")
    assert (out.route, out.fallback) == ("policy", True)
    out = _router(data=None)[0].classify("뭔가")
    assert (out.route, out.fallback) == ("policy", True)
    err = anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com"))
    out = _router(error=err)[0].classify("리뷰 사진 몇 장?")
    assert (out.route, out.fallback, out.usage) == ("policy", True, None)


def test_answers_endpoint_short_circuits_non_policy(setup):  # noqa: F811
    r, _ = _router({"route": "offtopic", "reply": "저는 정책 봇이라 점심 메뉴는 몰라요."})
    app.dependency_overrides[deps.get_question_router] = lambda: r
    try:
        body = TestClient(app).post("/policies/answers", json={"question": "오늘 점심 뭐 먹지"}).json()
    finally:
        app.dependency_overrides.pop(deps.get_question_router)
    assert body["route"] == "offtopic" and body["answer"].startswith("저는 정책 봇")
    assert body["sources"] == [] and body["usage"]["input_tokens"] == 300


def test_answers_endpoint_policy_goes_to_search(setup):  # noqa: F811
    r, _ = _router({"route": "policy"})
    app.dependency_overrides[deps.get_question_router] = lambda: r
    try:
        body = TestClient(app).post("/policies/answers", json={"question": "리뷰 누가 쓸 수 있어?"}).json()
    finally:
        app.dependency_overrides.pop(deps.get_question_router)
    assert body["route"] == "policy" and body["answer"].startswith("최신 결론:") and body["sources"]


def test_router_is_off_by_default():
    assert deps.get_question_router(Settings(_env_file=None, anthropic_api_key="k")) is None
    assert deps.get_question_router(Settings(_env_file=None, route_enabled=True)) is None  # 키 없음
    assert deps.get_question_router(Settings(_env_file=None, route_enabled=True, anthropic_api_key="k")) is not None


def test_eval_route_score_counts_missed_policy_separately():
    from scripts.eval_route import score
    items = [{"route": "policy"}, {"route": "policy"}, {"route": "chitchat"}, {"route": "offtopic"}]
    out = score(items, ["policy", "chitchat", "policy", "offtopic"])
    assert out["accuracy"] == 0.5 and out["policy_missed"] == 1 and out["sent_to_policy"] == 1
    assert out["confusion"] == {"chitchat→policy": 1, "policy→chitchat": 1}
