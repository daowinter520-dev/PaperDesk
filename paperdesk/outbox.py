"""Single-account durable outbox. Only read requests are retried after uncertain I/O."""
import time
from .wechat import Expired, Refused
from . import figures


TERMINAL = {'local', 'drafted', 'published', 'uncertain', 'blocked', 'rejected'}


def interrupted(row):
    if row.get('operation') == 'image':
        row.update(state='blocked', error='正文原图上传中断，尚未创建草稿。请重试。')
    else:
        row.update(state='uncertain', error='上次写入中断，请先在微信后台核对，未自动重发。')


def advance(row, account, client, save, cover_bytes, now=None, *, image_bytes=None):
    now = time.time() if now is None else now
    if row['state'] in TERMINAL or row.get('next', 0) > now:
        return
    if row['owner'] != account['appid'] or account['mode'] == 'local':
        return
    if row['state'] == 'writing':
        interrupted(row)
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
            # A daily image belongs to exactly one edition, not the account or a test draft.
            cache = row if row.get('auto_cover') else account
            pending = next((k for k in figures.SLOT.findall(row.get('html', '')) if k not in row.get('image_urls', {})), None)
            if pending:
                try:
                    data = image_bytes(pending)
                except (OSError, ValueError) as exc:
                    raise Refused('简报原图缺失或已变化，请恢复图片后重试。') from exc
                begin('image')
                url = figures.cdn(client.upload_image(data))
                row.setdefault('image_urls', {})[pending] = url
                row.update(state='ready', token_retry=False)
            elif not cache.get('media'):
                cover = cover_bytes()
                begin('cover')
                cache['media'] = client.cover(cover)
                row.update(state='ready')
            else:
                # Fixed uploads have immutable local filenames. Persist the choice with
                # the write intent, including when the remote response is lost.
                if cache is account:
                    row['draft_cover'] = account.get('cover', '')
                payload = row
                if 'html' in row:
                    content = figures.render(row)
                    payload = dict(row, html=content)
                    if len(content) > 20000 or len(content.encode()) > 1_000_000:
                        raise Refused('替换图片地址后正文过长，未创建草稿。')
                begin('draft')
                row.update(draft_id=client.draft(payload, cache['media']),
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
        if exc.code == 40007 and row.get('operation') == 'draft' and row.get('auto_cover'):
            row.pop('media', None)
        prefix = '正文原图上传失败，未建草稿。' if row.get('operation') == 'image' else ''
        row.update(state='blocked', error=prefix + str(exc))
    except Exception:
        if row['state'] == 'writing' and row.get('operation') == 'image':
            interrupted(row)
        elif row['state'] == 'writing':
            row.update(state='uncertain', error='微信写入结果未知，请核对后台。为防重复，系统不会再次提交。')
        else:
            attempts = row.get('retries', 0) + 1
            row.update(retries=attempts, error='连接或查询失败，将自动重试。', next=now + min(3600, 30 * 2 ** min(attempts, 7)))
    save()
