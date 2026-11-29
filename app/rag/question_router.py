"""멘션 질문 앞단 분류 (EXPERIMENTS 5) — 정책 질문만 검색·답변(비싼 경로)으로 보낸다.

봇이 규칙으로 거르는 인사("안녕")를 지나 온 메시지를 작은 모델(Haiku) 1회로 나눈다.
- policy   정책·기능 동작 질문 → 지금처럼 검색 + 답변
- chitchat 인사·잡담·감사 → 짧은 답(이 호출이 같이 만든다)
- summarize 정리·저장 요청("이거 정리해줘") → /정책정리 안내만. 쓰기는 명시적 트리거로만 (CLAUDE.md 원칙)
- code     코드·구현 위치 질문 → 지금은 안내 (7단계에서 코드 조회로 연결)
- offtopic 정책과 무관 → 짧게 거절

틀렸을 때의 비용이 다르다: 정책 질문을 잡담으로 보내면 답을 못 받지만, 잡담을 정책으로 보내면 돈만 조금 더 든다.
→ 애매하면 policy. 응답을 못 읽거나 호출이 실패해도 policy (분류 때문에 답변이 막히지 않게).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from app.llm import LLMClient, LLMError
from app.limits import LimitExceeded
from app.usage import Usage

log = logging.getLogger("policy-api")

ROUTES = ("policy", "chitchat", "summarize", "code", "offtopic")

SUMMARIZE_GUIDE = ("정리·저장은 해당 스레드에서 `/정책정리` 명령어로 해 주세요. "
                   "결과를 확인하고 승인해야 노션에 저장돼요.")
CODE_GUIDE = "코드·구현 위치 질문은 아직 답하지 못해요. 정책(기능이 어떻게 동작해야 하는지)을 물어봐 주세요."

PROMPT = """너는 팀 디스코드의 제품 정책 봇 앞에서 메시지를 분류한다. 메시지는 봇을 멘션한 질문이다.
route는 하나만 고른다.
- policy: 앱 기능이 어떻게 동작해야 하는지, 정해진 규칙·결정·정책서 내용을 묻는 것. 화면·버튼·문구·조건·예외·권한·수치 질문.
  지시어만 있는 후속 질문("그럼 비회원은?", "이거 정책이랑 맞아?")도 policy.
- chitchat: 인사·감사·칭찬·안부·봇에 대한 가벼운 말. 정책을 묻지 않는 것.
- summarize: 논의를 정리·저장·기록해 달라는 요청 ("이 스레드 정리해줘", "결정사항 노션에 올려줘").
- code: 코드·구현 위치·클래스·API 응답 형식처럼 소스 코드를 봐야 답할 수 있는 질문.
- offtopic: 제품과 무관한 질문 (날씨, 점심 메뉴, 일반 상식, 다른 회사 이야기).
애매하면 policy를 고른다. policy를 다른 것으로 잘못 보내는 쪽이 훨씬 나쁘다.
reply: chitchat·offtopic일 때만 한국어 1~2문장, 친근한 해요체. offtopic이면 정책 봇이라 답하기 어렵다고 짧게.
다른 route는 reply를 비운다."""

ROUTE_TOOL = {
    "name": "submit_route",
    "description": "분류 결과를 제출한다.",
    "input_schema": {
        "type": "object",
        "properties": {"route": {"type": "string", "enum": list(ROUTES)}, "reply": {"type": "string"}},
        "required": ["route"],
    },
}


@dataclass
class RouteResult:
    route: str
    reply: str = ""
    usage: Usage | None = None
    fallback: bool = False   # 응답을 못 읽었거나 호출이 실패해 policy로 보낸 경우


class QuestionRouter:
    def __init__(self, api_key: str, model: str, client=None):
        # 예산 확인·사용량 기록·오류 분류는 app/llm.py (client: 테스트용 가짜)
        self.llm = LLMClient(api_key, client=client)
        self.model = model

    def classify(self, question: str, context: str | None = None, user: str | None = None) -> RouteResult:
        # 맥락은 지시어 해석용으로만 짧게 (분류에 긴 대화는 필요 없고 토큰만 든다)
        ctx = f"<conversation>\n{context[-1000:]}\n</conversation>\n\n" if context else ""
        try:
            msg = self.llm.create(
                "route", model=self.model, user=user, max_tokens=200, system=PROMPT,
                tools=[ROUTE_TOOL], tool_choice={"type": "tool", "name": "submit_route"},
                messages=[{"role": "user", "content": f"{ctx}메시지: {question}"}],
            )
        except (LLMError, LimitExceeded) as e:
            log.warning("질문 분류 실패 → policy로 진행: %s", e)
            return RouteResult("policy", fallback=True)
        usage = getattr(msg, "usage_record", None)
        data = next((b.input for b in msg.content if getattr(b, "type", "") == "tool_use"), None) or {}
        route = data.get("route")
        if route not in ROUTES:
            log.warning("질문 분류 응답을 읽지 못함 → policy: %r", data)
            return RouteResult("policy", usage=usage, fallback=True)
        reply = (data.get("reply") or "").strip()
        if route == "summarize":
            reply = SUMMARIZE_GUIDE
        elif route == "code":
            reply = CODE_GUIDE
        elif route in ("chitchat", "offtopic") and not reply:
            reply = "정책 관련해서 궁금한 걸 물어봐 주세요."
        return RouteResult(route, reply if route != "policy" else "", usage)
