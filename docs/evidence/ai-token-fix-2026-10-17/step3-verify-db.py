"""Verify QA-only ledger/results and repeat migration against isolated cloned DB."""
import asyncio,json,hashlib
from pathlib import Path
import asyncpg
ROOT=Path(__file__).resolve().parents[3];OUT=Path(__file__).parent
DSN='postgresql://postgres@127.0.0.1:55437/ai_token_acceptance_20261017'
async def main():
 c=await asyncpg.connect(DSN);report={'source':'isolated clone; never production','qa_user_id':1446}
 async with c.transaction(readonly=True):
  report['ledger']=dict(await c.fetchrow('''SELECT u.ai_tokens AS balance,10000-COALESCE((SELECT sum(tokens_used) FROM ai_token_usage WHERE user_id=u.id),0) AS expected_balance,
   (SELECT count(*) FROM ai_token_operations WHERE user_id=u.id AND refunded>charged) AS excessive_refunds,
   (SELECT count(*) FROM ai_token_operations WHERE user_id=u.id AND status='reserved') AS reserved
   FROM users u WHERE u.id=1446'''))
  report['actions']=[dict(r) for r in await c.fetch('SELECT action,count(*) AS rows,sum(tokens_used) AS net_used FROM ai_token_usage WHERE user_id=1446 GROUP BY action ORDER BY action')]
  report['results']=dict(await c.fetchrow('''SELECT (SELECT count(*) FROM ai_generations WHERE user_id=1446 AND kind='text' AND length(trim(result_text))>0) AS nonempty_texts,
   (SELECT count(*) FROM ai_generations WHERE user_id=1446 AND kind='image') AS images,
   (SELECT length(html_content) FROM ai_landings WHERE id=5 AND user_id=1446) AS landing_html_length,
   (SELECT count(*) FROM ai_content_session_posts WHERE session_id=10 AND length(trim(message_text))>0) AS nonempty_content_posts,
   (SELECT count(*) FROM ai_content_session_posts WHERE session_id=10 AND (message_text IS NULL OR trim(message_text)='')) AS empty_content_posts'''))
  report['batch']=[dict(r) for r in await c.fetch("SELECT i.status,count(*) AS items,sum(o.charged) AS charged,sum(o.refunded) AS refunded FROM ai_content_job_items i JOIN ai_content_jobs j ON j.id=i.job_id JOIN ai_token_operations o ON o.id=i.operation_id WHERE j.user_id=1446 GROUP BY i.status ORDER BY i.status")]
  report['lm']=dict(await c.fetchrow("SELECT s.status,s.lead_magnet_id,s.pin_post_id,p.status AS publication_status,length(s.lm_content) AS text_length FROM ai_design_sessions s JOIN pin_posts p ON p.id=s.pin_post_id WHERE s.id=23 AND s.user_id=1446"))
 assert report['ledger']['balance']==report['ledger']['expected_balance']
 assert report['ledger']['excessive_refunds']==report['ledger']['reserved']==0
 assert report['results']['nonempty_content_posts']==29 and report['results']['empty_content_posts']==0
 assert report['results']['landing_html_length']>1000
 assert report['lm']['status']=='completed' and report['lm']['publication_status']=='draft'
 assert sum(v['charged'] for v in report['batch'])==250
 assert sum(v['refunded'] for v in report['batch'])==8
 assert sum(v['charged']-v['refunded'] for v in report['batch'])==242
 async def fingerprints():
  out={}
  for table in ('users','ai_token_usage','ai_token_operations','ai_generations','ai_design_sessions','ai_landings','ai_content_jobs','ai_content_job_items','ai_content_session_posts'):
   out[table]=await c.fetchval(f"SELECT md5(COALESCE(string_agg(row_to_json(t)::text,'|' ORDER BY row_to_json(t)::text),'')) FROM {table} t")
  return out
 async with c.transaction(readonly=True):before=await fingerprints()
 async with c.transaction():await c.execute((ROOT/'backend-python/migrations/118_ai_token_operations.sql').read_text())
 async with c.transaction(readonly=True):after=await fingerprints()
 assert before==after,(before,after)
 report['repeat_migration']={'transactional':True,'all_nine_table_fingerprints_unchanged':before==after}
 report['all_assertions_passed']=True
 (OUT/'step3-db-verification.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
 print(json.dumps({'all_assertions_passed':True,'balance':report['ledger'],'batch':report['batch'],'results':report['results']},ensure_ascii=False));await c.close()
asyncio.run(main())
