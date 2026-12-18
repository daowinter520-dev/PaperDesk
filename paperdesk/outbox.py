"""Single-account durable outbox. Only read requests are retried after uncertain I/O."""
import time
from .wechat import Expired, Refused


TERMINAL = {'local', 'drafted', 'published', 'uncertain', 'blocked', 'rejected'}


def advance(row, account, client, save, cover_bytes, now=None):
    now = time.time() if now is None else now
    if row['state'] in TERMINAL or row.get('next', 0) > now:
        return
    if row['owner'] != account['appid'] or account['mode'] == 'local':
        return
    if row['state'] == 'writing':
        row.update(state='uncertain', error='上次写入中断，请先在微信后台核对，未自动重发。')
        save()
        return
    # A downgrade cannot implicitly turn an existing public request into a new draft or vice versa.
    if row['mode'] == 'publish' and account['mode'] != 'publish' and not row.get('publish_id'):
        return
    row.update(error='', next=0)
    def begin(op):
        row.update(state='writing', operation=op)
        save()
    try:
        client.auth()
        if row.get('publish_id'):
            result = client.status(row['publish_id'])
            code = result['publish_status']
            if code == 0:
                items = result.get('article_detail', {}).get('item', [])
                row.update(state='published', url=items[0].get('article_url', '') if items else '')
            elif code == 1:
                row.update(state='checking', next=now + 60)
            else:
                row.update(state='rejected', error=f'微信未确认发表（状态 {code}），请查看公众号后台。')
        elif not row.get('draft_id'):
            if not account.get('media'):
                cover = cover_bytes()
                begin('cover')
                account['media'] = client.cover(cover)
                row.update(state='ready')
            else:
                begin('draft')
                row.update(draft_id=client.draft(row, account['media']),
                           state='drafted' if row['mode'] == 'draft' else 'ready')
        else:
            begin('submit')
            row.update(publish_id=client.submit(row['draft_id']), state='checking', next=now + 15)
    except Expired as exc:
        # Only retry an explicit token rejection, never a timeout during a write.
        if row.get('token_retry'):
            row.update(state='blocked', error=str(exc))
        else:
            row.update(state='checking' if row.get('publish_id') else 'ready', token_retry=True,
                       error='令牌已失效，稍后自动重新获取。', next=now + 30)
    except Refused as exc:
        row.update(state='blocked', error=str(exc))
    except Exception:
        if row['state'] == 'writing':
            row.update(state='uncertain', error='微信写入结果未知，请核对后台。为防重复，系统不会再次提交。')
        else:
            attempts = row.get('retries', 0) + 1
            row.update(retries=attempts, error='连接或查询失败，将自动重试。', next=now + min(3600, 30 * 2 ** min(attempts, 7)))
    save()
