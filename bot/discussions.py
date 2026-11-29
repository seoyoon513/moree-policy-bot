"""정리 안 된 디스코드 논의 모으기 (EXPERIMENTS 6) — 봇 쪽은 메시지를 API로 보내기만 한다.

디스코드 봇 API에는 메시지 검색이 없어서, 지정 채널(DISCUSSION_CHANNEL_IDS)의 메시지를 받는 대로
API(/discussions/messages)로 보낸다. 저장·인덱싱·검색은 API가 한다 (app/discussions.py).
- 스레드·포럼 글은 부모 채널 ID로 지정 여부를 본다 (스레드는 계속 새로 생기므로)
- 봇이 쓴 메시지는 보내지 않는다 (봇 답변은 이미 정리된 정보를 다시 말한 것)
- 시작할 때 한 번 지난 메시지를 채운다 (DISCUSSION_BACKFILL_DAYS). API가 같은 메시지는 무시한다
"""
import logging
from datetime import datetime, timedelta, timezone

import discord

from bot.policy_search import call_api

log = logging.getLogger("policy-bot")

BATCH = 100              # API 한 번에 보내는 메시지 수 (API 제한 200)
THREADS_PER_CHANNEL = 50  # 채우기: 채널당 보관된 스레드 최대 수
MESSAGES_PER_THREAD = 300


def _parent(channel) -> object:
    return getattr(channel, "parent", None) if isinstance(channel, discord.Thread) else None


def is_watched(message: discord.Message, channel_ids: set[int]) -> bool:
    if not channel_ids or message.author.bot or not message.guild:
        return False
    parent = _parent(message.channel)
    return message.channel.id in channel_ids or (parent is not None and parent.id in channel_ids)


def to_payload(message: discord.Message) -> dict:
    """API의 DiscussionMessage 형식. 스레드면 스레드 단위로, 일반 채널이면 채널 하나를 한 묶음으로 본다."""
    ch = message.channel
    parent = _parent(ch)
    in_thread = parent is not None
    content = message.content or ""
    if message.attachments:
        content += "".join(f" [첨부: {a.filename}]" for a in message.attachments)
    return {
        "message_id": str(message.id),
        "thread_id": str(ch.id),
        "thread_name": ch.name if in_thread else f"#{getattr(ch, 'name', '')}",
        "channel_name": (parent.name if in_thread else getattr(ch, "name", "")) or "",
        "author": getattr(message.author, "display_name", None) or message.author.name,
        "content": content[:4000],
        "created_at": message.created_at.isoformat(),
        "jump_url": message.jump_url,
    }


async def send(payloads: list[dict]) -> int:
    """API로 보낸다. 실패는 로그만 (질문 답변·정리 흐름을 막지 않는다). 보낸 수를 돌려준다."""
    sent = 0
    for i in range(0, len(payloads), BATCH):
        code, data = await call_api("POST", "/discussions/messages", json={"messages": payloads[i:i + BATCH]})
        if code != 202:
            log.warning("디스코드 논의 전송 실패 (%s): %s", code, data.get("detail"))
            return sent
        sent += len(payloads[i:i + BATCH])
    return sent


async def delete(message_id: int) -> None:
    code, data = await call_api("DELETE", f"/discussions/messages/{message_id}")
    if code != 202:
        log.warning("디스코드 논의 삭제 반영 실패 (%s): %s", code, data.get("detail"))


async def backfill(client: discord.Client, channel_ids: set[int], days: int) -> int:
    """지정 채널의 최근 메시지(스레드 포함)를 한 번 보낸다. 봇 시작 시 1회."""
    if not channel_ids or days <= 0:
        return 0
    after = datetime.now(timezone.utc) - timedelta(days=days)
    total = 0
    for cid in channel_ids:
        channel = client.get_channel(cid)
        if channel is None:
            log.warning("디스코드 논의: 채널 %s를 찾을 수 없음 (봇 권한·ID 확인)", cid)
            continue
        threads = list(getattr(channel, "threads", []))
        try:
            async for t in channel.archived_threads(limit=THREADS_PER_CHANNEL):
                if (t.archive_timestamp or after) >= after:
                    threads.append(t)
        except (AttributeError, discord.HTTPException):
            pass  # 보관 스레드가 없는 채널 종류이거나 권한 없음
        sources = threads + ([channel] if isinstance(channel, discord.TextChannel) else [])
        for src in sources:
            try:
                payloads = [to_payload(m) async for m in src.history(limit=MESSAGES_PER_THREAD, after=after)
                            if not m.author.bot]
            except discord.HTTPException as e:
                log.warning("디스코드 논의: %s 기록을 읽지 못함 (%s)", getattr(src, "name", src), e)
                continue
            total += await send(payloads)
    log.info("디스코드 논의 채우기 완료: 메시지 %d개 (채널 %d, 최근 %d일)", total, len(channel_ids), days)
    return total
