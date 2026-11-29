"""정리 안 된 디스코드 논의 수집 API (EXPERIMENTS 6). 봇이 지정 채널의 메시지를 보낸다.

- POST   /discussions/messages             : 새 메시지·수정 (같은 message_id면 덮어씀, 안 바뀐 건 무시)
- DELETE /discussions/messages/{message_id}: 삭제된 메시지 (원문을 검색에서 빼야 한다)
인덱싱은 백그라운드 처리기가 한다 (app/discussions.DiscussionIndexer).
"""
from fastapi import APIRouter, Depends, HTTPException, status

from app.api.deps import require_api_key
from app.api.schemas import DiscussionBatch
from app.discussions import DiscussionLog
from shared.config import Settings, get_settings

router = APIRouter(prefix="/discussions", tags=["discussions"], dependencies=[Depends(require_api_key)])


def _enabled(s: Settings) -> None:
    if not s.discussion_enabled:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "디스코드 논의 수집이 꺼져 있어요 (DISCUSSION_ENABLED)")


@router.post("/messages", status_code=status.HTTP_202_ACCEPTED, summary="디스코드 메시지 수집")
def add_messages(body: DiscussionBatch, s: Settings = Depends(get_settings)):
    _enabled(s)
    written = DiscussionLog(s.data_dir, s.discussion_retention_days).upsert([m.model_dump() for m in body.messages])
    return {"received": len(body.messages), "written": written}


@router.delete("/messages/{message_id}", status_code=status.HTTP_202_ACCEPTED, summary="삭제된 메시지 반영")
def delete_message(message_id: str, s: Settings = Depends(get_settings)):
    _enabled(s)
    DiscussionLog(s.data_dir, s.discussion_retention_days).delete(message_id)
    return {"deleted": message_id}
