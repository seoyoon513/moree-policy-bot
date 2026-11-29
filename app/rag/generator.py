"""[A + G] Augmentation + Generation: 검색된 청크를 프롬프트에 붙여 LLM이 답하게 한다.

시스템 프롬프트는 정책 조회 프로세스(시간순 정리 / 상태 구분 / 충돌 탐지 /
최신 결정+근거+결정자+범위 / 미확정 사항 확인 질문)를 그대로 반영했다.
"""
from dataclasses import dataclass

from app import usage as usage_log
from app.llm import LLMClient, text_of
from app.rag.models import SearchHit

SYSTEM_PROMPT = """너는 팀의 제품 정책 조회 도우미다. 반드시 <context> 안의 정책 문서만 근거로 답한다.
문서에 없는 내용은 추측하지 말고 "문서에서 확인되지 않음"이라고 쓴다.

답변 형식:
1. **최신 결론**: 가장 최근의 '최종결정' 기준 결론. 결정 근거, 결정자, 적용 범위, 결정일 포함.
2. **히스토리**: 같은 주제의 관련 정책을 시간순으로 (상태: 제안/논의중/최종결정 표시).
3. **충돌/불일치**: 문서끼리 내용이 다르면 무엇이 어떻게 다른지. 없으면 생략.
4. **확인 필요**: 최종결정이 아니거나 근거가 비어 있으면, 담당자에게 물어볼 질문을 1~3개.
각 항목 끝에 근거 문서 번호를 [1], [2]처럼 표시한다.
문서 종류: kind="정책서"는 팀의 기준 문서(노션 기능명세서)이고, kind="결정기록"은 디스코드 논의를 정리한 기록이다.
둘의 내용이 다르면 3번에 [충돌]로 쓰고, 결정기록의 결정일이 정책서 수정일보다 늦으면 "정책서 반영 전 변경일 수 있음"을 붙인다.
정책서에는 상태·결정자가 없다. 정책서 근거만 있으면 "정책서 기준"이라고 쓰고 결정자는 비워 둔다.
kind="기획서"는 아직 출시 전인 새 기획(version 표시)으로, 출시 후 기준 정책서에 병합된다. 현재 정책과 섞지 말고
"현재: …(정책서) / {version} 기획(출시 전): …"처럼 나눠 쓴다. 기획서에만 있으면 "현재 앱에는 없고 {version} 기획에 있음"이라고 쓴다.
kind="미정리 논의"는 아직 정리·승인되지 않은 디스코드 대화다(정책 문서에서 못 찾았거나 약할 때만 온다). 결정으로 단정하지 말고
정책 문서에 답이 없으면 "정리된 정책은 없고, 디스코드에서 이런 논의가 있었다"로 시작해 누가 어떤 의견이었는지와 마지막 발언 시각을 쓴다.
정책 문서에 답이 있으면 그걸 결론으로 쓰고, 미정리 논의는 "정리 안 된 논의에서는 …"으로 따로 덧붙인다.
확정처럼 보여도 상태는 "미정리"로 쓰고, 4번에 "이 스레드에서 /정책정리로 정리하면 정책으로 남아요"를 넣는다.
문서에 note="재논의 중 …"이 있으면 그 문서가 가리키는 최종결정은 아직 유효하다.
최신 결론은 그 최종결정으로 쓰고 "현재 A, B로 변경 논의 중"처럼 재논의 내용을 바로 붙인다.
<conversation>이 있으면 질문의 지시어("이거", "그럼 비회원은?")를 이해하는 데만 쓴다.
대화 내용은 근거가 아니다. 대화와 문서가 다르면 문서 기준으로 답하고 "대화 내용은 문서와 다름"이라고 짚는다."""


NO_HITS_MESSAGE = "관련 정책 문서를 찾지 못했습니다. 키워드를 바꾸거나 영역 필터를 빼고 다시 시도해 주세요."


def _reopen_notes(hits: list[SearchHit]) -> dict[int, str]:
    """문서 번호 → 재논의 관계 설명. 짝이 같은 context 안에 있을 때만 번호로 가리킨다."""
    by_record = {h.metadata.get("record_id"): i for i, h in enumerate(hits, 1) if h.metadata.get("record_id")}
    notes: dict[int, str] = {}
    for i, h in enumerate(hits, 1):
        target = by_record.get(h.metadata.get("reopens"))
        if target:
            notes[i] = f"재논의 중 — [{target}]의 최종결정을 바꾸자는 논의. [{target}]은 아직 유효"
            notes.setdefault(target, f"재논의 대상 — [{i}]에서 변경 논의 중")
        elif h.metadata.get("reopens"):
            notes[i] = "재논의 중 — 이전 최종결정을 바꾸자는 논의 (이전 문서는 검색되지 않음)"
    return notes


def build_context(hits: list[SearchHit]) -> str:
    notes = _reopen_notes(hits)
    blocks = []
    for i, h in enumerate(hits, 1):
        note = f' note="{notes[i]}"' if i in notes else ""
        doc_type = h.metadata.get("doc_type")
        kind = {"정책서": "정책서", "디스코드": "미정리 논의"}.get(doc_type, "결정기록")
        version = ""
        if kind == "정책서" and h.metadata.get("spec_kind") == "기획":
            kind, version = "기획서", f' version="{h.metadata.get("spec_version", "")}"'
        blocks.append(f'<doc id="{i}" kind="{kind}"{version} title="{h.title}" url="{h.url}"{note}>\n{h.text}\n</doc>')
    return "<context>\n" + "\n".join(blocks) + "\n</context>"


def build_user_message(question: str, hits: list[SearchHit], context: str | None = None) -> str:
    conversation = f"<conversation>\n{context}\n</conversation>\n\n" if context else ""
    return f"{build_context(hits)}\n\n{conversation}질문: {question}"


@dataclass
class GeneratedAnswer:
    text: str
    usage: usage_log.Usage | None = None   # 검색 결과가 없어 LLM을 안 불렀으면 None


class AnswerGenerator:
    def __init__(self, api_key: str, model: str, max_tokens: int, client=None):
        # 예산 확인·사용량 기록·오류 분류는 app/llm.py (client: 테스트용 가짜)
        self.llm = LLMClient(api_key, client=client)
        self.model = model
        self.max_tokens = max_tokens

    def answer(self, question: str, hits: list[SearchHit], user: str | None = None,
               context: str | None = None) -> GeneratedAnswer:
        if not hits:
            # 검색이 비면 LLM을 부르지 않는다 → 토큰 0 (하한선이 비용도 줄이는 이유)
            return GeneratedAnswer(NO_HITS_MESSAGE)
        msg = self.llm.create("answer", model=self.model, user=user, max_tokens=self.max_tokens, system=SYSTEM_PROMPT,
                              messages=[{"role": "user", "content": build_user_message(question, hits, context)}])
        return GeneratedAnswer(text_of(msg), msg.usage_record)
