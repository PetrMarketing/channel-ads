#!/usr/bin/env python3
"""Read-only reconciliation and restoration dry-run; never alters balances.

Run on the intended host explicitly:
python backend-python/scripts/reconcile_ai_tokens.py --docker-container channel-ads-db \
    --db-user channel_ads --db-name channel_ads --output /tmp/ai-token-reconciliation.json

No automatic deductions or generated UPDATEs. Unexplained history is held for
manual review; an old paid marker alone does not prove whether credit arrived.
"""
import argparse
import json
import subprocess
from pathlib import Path

SQL = """
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='20s';
WITH usage AS (
    SELECT user_id, SUM(tokens_used) FILTER (WHERE action NOT IN ('ai_token_purchase','subscription_bonus','season_reward')) AS net,
        SUM(tokens_used) FILTER (WHERE action='ai_design') AS design_charged,
        -SUM(tokens_used) FILTER (WHERE action='ai_design_refund') AS design_refunded,
        COUNT(*) FILTER (WHERE action='admin_adjust' AND to_jsonb(ai_token_usage)->>'operation_id' IS NULL) AS legacy_admin_count,
        SUM(tokens_used) FILTER (WHERE action='admin_adjust' AND to_jsonb(ai_token_usage)->>'operation_id' IS NULL) AS legacy_admin_signed_sum
    FROM ai_token_usage GROUP BY user_id
), purchases AS (
    SELECT user_id,SUM(tokens) AS paid FROM ai_token_purchases
    WHERE payment_status='paid' GROUP BY user_id
), bonuses AS (
    SELECT user_id,SUM(tokens_granted) AS granted FROM user_subscription_bonuses GROUP BY user_id
), rewards AS (
    SELECT user_id,SUM(tokens_granted) AS granted FROM season_rewards GROUP BY user_id
), accounts AS (
    SELECT substr(md5('audit-2026-10-17:'||u.id),1,12) AS account,
        COALESCE(u.ai_tokens,0) AS observed_balance,
        COALESCE(p.paid,0) AS paid_tokens,COALESCE(b.granted,0) AS subscription_tokens,
        COALESCE(r.granted,0) AS season_tokens,COALESCE(a.net,0) AS net_used,
        COALESCE(a.design_charged,0) AS design_charged,
        COALESCE(a.design_refunded,0) AS design_refunded,
        COALESCE(a.legacy_admin_count,0) AS legacy_admin_count,
        COALESCE(a.legacy_admin_signed_sum,0) AS legacy_admin_signed_sum,
        COALESCE(p.paid,0)+COALESCE(b.granted,0)+COALESCE(r.granted,0)-COALESCE(a.net,0) AS reconstructed_balance
    FROM users u LEFT JOIN usage a ON a.user_id=u.id LEFT JOIN purchases p ON p.user_id=u.id
    LEFT JOIN bonuses b ON b.user_id=u.id LEFT JOIN rewards r ON r.user_id=u.id
    WHERE a.user_id IS NOT NULL OR p.user_id IS NOT NULL OR COALESCE(u.ai_tokens,0) <> 0
)
SELECT json_build_object('snapshot_at',NOW(),'mode','read_only_dry_run','accounts',
    COALESCE((SELECT json_agg(q ORDER BY account) FROM (
        SELECT *,observed_balance-reconstructed_balance AS unexplained_delta,
            GREATEST(design_refunded-design_charged,0) AS minimum_excess_design_refund
        FROM accounts) q),'[]'::json));
COMMIT;
"""


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--docker-container',required=True)
    parser.add_argument('--db-user',required=True)
    parser.add_argument('--db-name',required=True)
    parser.add_argument('--output',required=True,type=Path)
    args=parser.parse_args()
    result=subprocess.run(['docker','exec','-i',args.docker_container,'psql','-X','-qAt',
        '-v','ON_ERROR_STOP=1','-U',args.db_user,'-d',args.db_name],input=SQL,text=True,
        capture_output=True,timeout=45)
    if result.returncode:
        raise SystemExit('Read-only reconciliation failed; check database access and schema locally. No changes applied.')
    data=json.loads(result.stdout)
    for row in data['accounts']:
        row['restoration_proposal']={
            'status':'manual_review' if row['unexplained_delta'] or row['minimum_excess_design_refund'] or row['legacy_admin_count'] else 'balanced',
            'automatic_change':0,
            'reason':('Legacy admin_adjust has inverted or ambiguous signs; compare admin audit before any correction.' if row['legacy_admin_count'] else 'History can omit opening balances and manual grants; no client deduction is authorized.')}
    data['balance_updates_executed']=0
    data['caveat']='Aggregate excess refund is a lower bound, not an amount authorized for deduction; provider/payment evidence and owner review are required.'
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({'mode':data['mode'],'accounts':len(data['accounts']),
        'manual_review':sum(r['restoration_proposal']['status']=='manual_review' for r in data['accounts']),
        'balance_updates_executed':0}))


if __name__=='__main__':
    main()
