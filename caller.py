import asyncio
import html
import os
import re
import time
import httpx
from dotenv import load_dotenv
from db import get_conn

load_dotenv()

_SOL_RE = re.compile(r'(?<![1-9A-HJ-NP-Za-km-z])([1-9A-HJ-NP-Za-km-z]{32,44})(?![1-9A-HJ-NP-Za-km-z])')
_SYM_RE = re.compile(r'(?<![A-Za-z0-9])\$([A-Za-z][A-Za-z0-9]{1,19})\b')

_E = {
    'name':    '6060113264547734991',
    'stats':   '6062210205020593092',
    'row':     '6059753926108914247',
    'dev':     '6062087188567301883',
    'dex_yes': '6059961909900224480',
    'dex_no':  '6062312597040931484',
    'ca':      '6060120084955799535',
    'rat':     '6323200468356964397',
    'socials': '6062001594164059550',
    'ad':      '5433727851050329182',
    'boost':   '6064221035694137511',
    'holders': '6066355119044173837',
    'callers':   '6068944365848371415',
    'og_search': '6068672674807160812',
    'og_name':   '6068748957721306537',
    'og_ticker': '6069101703385325744',
    'pumpfun':   '6071410024968626336',
    'bonk':      '6073189464279099009',
    'agent':     '6071212151530332637',
    'cashback':  '6073286775353129567',
    'broadcast': '6060113264547734991',
    '1':   '6066855761907032447', '1t':  '6066457498179608917',
    '2':   '6066880432199181311', '2t':  '6066769995705097452',
    '3':   '6066559422048510682', '3t':  '6066856453396766518',
    '4':   '6066415038132920384', '4t':  '6066893806727343570',
    '5':   '6066627140797865939', '5t':  '6066680342557762248',
    '6':   '6066901907035660762', '6t':  '6066865597382141012',
    '7':   '6066394443764736026', '7t':  '6066852974473257914',
    '8':   '6066658562778604042', '8t':  '6066646657129259688',
    '9':   '6064126378909901578', '9t':  '6066498437807877132',
    '10':  '6066699730040135533', '10t': '6066589448164876497',
}

def _em(key: str, fb: str = '•') -> str:
    return f'<tg-emoji emoji-id="{_E[key]}">{fb}</tg-emoji>'

_RANK_FB = {1: '1️⃣', 2: '2️⃣', 3: '3️⃣', 4: '4️⃣', 5: '5️⃣',
            6: '6️⃣', 7: '7️⃣', 8: '8️⃣', 9: '9️⃣', 10: '🔟'}

def _rank_em(rank: int, has_portfolio: bool) -> str:
    key = f'{rank}t' if has_portfolio else str(rank)
    return _em(key, _RANK_FB.get(rank, str(rank)))

def find_ca(text: str) -> str | None:
    for m in _SOL_RE.finditer(text):
        return m.group(1)
    return None

def find_symbol(text: str) -> str | None:
    """Returns $SYMBOL ticker if no CA is present in the text."""
    if find_ca(text):
        return None
    m = _SYM_RE.search(text)
    return m.group(1).upper() if m else None

async def search_by_symbol(symbol: str) -> dict | None:
    """Search DexScreener by symbol, return best Solana pair by liquidity."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get('https://api.dexscreener.com/latest/dex/search', params={'q': symbol})
        if r.status_code != 200:
            return None
        pairs = [
            p for p in (r.json().get('pairs') or [])
            if p.get('chainId') == 'solana'
            and (p.get('baseToken') or {}).get('symbol', '').upper() == symbol.upper()
        ]
        if not pairs:
            return None
        return max(pairs, key=lambda p: float((p.get('liquidity') or {}).get('usd') or 0))
    except Exception:
        return None


async def fetch_pair(ca: str) -> dict | None:
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(f'https://api.dexscreener.com/latest/dex/tokens/{ca}')
    if r.status_code != 200:
        return None
    pairs = r.json().get('pairs') or []
    if not pairs:
        return None
    return max(pairs, key=lambda p: float((p.get('liquidity') or {}).get('usd') or 0))


async def fetch_pumpfun_mcap(ca: str) -> float | None:
    """Return usd_market_cap from pump.fun API for pre-graduation tokens; None if graduated or error."""
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            r = await client.get(f'https://frontend-api.pump.fun/coins/{ca}')
        if r.status_code != 200:
            return None
        data = r.json()
        if data.get('complete'):
            return None
        mcap = data.get('usd_market_cap')
        return float(mcap) if mcap else None
    except Exception:
        return None


async def fetch_rug(ca: str) -> dict:
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(f'https://api.rugcheck.xyz/v1/tokens/{ca}/report')
        return r.json() if r.status_code == 200 else {}
    except Exception:
        return {}


_RPC   = f"https://mainnet.helius-rpc.com/?api-key={os.environ['HELIUS_KEY']}"
_BURN  = {'1nc1nerator11111111111111111111111111111111', '11111111111111111111111111111111'}
_SYSTEM = '11111111111111111111111111111111'

_TOKEN_PROGRAM = 'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA'

async def _get_wallet_tokens(owner: str, client: httpx.AsyncClient) -> list[dict]:
    """Returns [{mint, amount}] for all non-zero token accounts owned by `owner`."""
    try:
        r = await client.post(_RPC, json={
            'jsonrpc': '2.0', 'id': 1,
            'method': 'getTokenAccountsByOwner',
            'params': [owner,
                       {'programId': _TOKEN_PROGRAM},
                       {'encoding': 'jsonParsed', 'commitment': 'confirmed'}],
        })
        if r.status_code != 200:
            return []
        value = (r.json().get('result') or {}).get('value') or []
        out   = []
        for acct in value:
            info   = ((((acct.get('account') or {}).get('data') or {}).get('parsed') or {}).get('info') or {})
            mint   = info.get('mint', '')
            amount = float((info.get('tokenAmount') or {}).get('uiAmount') or 0)
            if mint and amount > 0:
                out.append({'mint': mint, 'amount': amount})
        return out
    except Exception:
        return []


_WALLET_CACHE: dict[str, dict] = {}
_WALLET_TTL = 600  # 10 minutes — portfolio changes slowly

def _wallet_emoji(total_usd: float) -> str:
    if total_usd >= 10_000: return '🐳'
    if total_usd >= 5_000:  return '🐬'
    if total_usd >= 1_000:  return '🐟'
    if total_usd >= 100:    return '🦐'
    return '🪸'

_WSOL = 'So11111111111111111111111111111111111111112'

async def _get_wallet_activity(owner: str, token_acct: str, client: httpx.AsyncClient) -> list[int]:
    """Returns recent block times for this wallet, excluding any txs involving token_acct.
    This strips out trades on the scanned token so only unrelated activity is compared."""
    try:
        owner_r = await client.post(_RPC, json={
            'jsonrpc': '2.0', 'id': 1,
            'method': 'getSignaturesForAddress',
            'params': [owner, {'limit': 10, 'commitment': 'confirmed'}],
        })
        token_r = await client.post(_RPC, json={
            'jsonrpc': '2.0', 'id': 2,
            'method': 'getSignaturesForAddress',
            'params': [token_acct, {'limit': 20, 'commitment': 'confirmed'}],
        })
        if owner_r.status_code != 200:
            return []
        token_times: set[int] = set()
        if token_r.status_code == 200:
            token_times = {int(s['blockTime']) for s in (token_r.json().get('result') or []) if s.get('blockTime')}
        return [int(s['blockTime']) for s in (owner_r.json().get('result') or [])
                if s.get('blockTime') and int(s['blockTime']) not in token_times]
    except Exception:
        return []


async def _get_funded_by(owner: str, client: httpx.AsyncClient) -> tuple[str | None, int | None]:
    """Returns (funder_address, funded_at_timestamp) from the wallet's first-ever transaction.
    Only reliable for fresh wallets (<1000 total txs). Returns (None, None) for old wallets."""
    try:
        r = await client.post(_RPC, json={
            'jsonrpc': '2.0', 'id': 1,
            'method': 'getSignaturesForAddress',
            'params': [owner, {'limit': 1000, 'commitment': 'confirmed'}],
        })
        if r.status_code != 200:
            return None, None
        sigs = r.json().get('result') or []
        if not sigs or len(sigs) >= 1000:
            return None, None  # wallet too old or no history
        oldest    = sigs[-1]
        funded_at = int(oldest.get('blockTime') or 0)
        tx_r = await client.post(_RPC, json={
            'jsonrpc': '2.0', 'id': 2,
            'method': 'getTransaction',
            'params': [oldest['signature'], {
                'encoding': 'jsonParsed', 'commitment': 'confirmed',
                'maxSupportedTransactionVersion': 0,
            }],
        })
        if tx_r.status_code != 200:
            return None, None
        tx   = tx_r.json().get('result') or {}
        keys = ((tx.get('transaction') or {}).get('message') or {}).get('accountKeys') or []
        if not keys:
            return None, None
        first = keys[0]
        fee_payer = first.get('pubkey', '') if isinstance(first, dict) else str(first)
        if fee_payer and fee_payer != owner:
            return fee_payer, funded_at
        return None, None
    except Exception:
        return None, None


async def _get_funded_by_cached(owner: str, client: httpx.AsyncClient) -> tuple[str | None, int | None]:
    """DB-cached wrapper for _get_funded_by. Hits Helius only once per wallet, ever."""
    with get_conn() as c:
        row = c.execute('SELECT funded_by, funded_at FROM wallet_funded_by WHERE owner=?', (owner,)).fetchone()
    if row is not None:
        return (row['funded_by'], row['funded_at'])
    result = await _get_funded_by(owner, client)
    with get_conn() as c:
        c.execute('INSERT OR REPLACE INTO wallet_funded_by (owner, funded_by, funded_at) VALUES (?,?,?)',
                  (owner, result[0], result[1]))
    return result


async def _get_sol_balance(owner: str, client: httpx.AsyncClient) -> float:
    try:
        r = await client.post(_RPC, json={
            'jsonrpc': '2.0', 'id': 1,
            'method': 'getBalance',
            'params': [owner, {'commitment': 'confirmed'}],
        })
        if r.status_code != 200:
            return 0.0
        return float((r.json().get('result') or {}).get('value') or 0) / 1e9
    except Exception:
        return 0.0

async def fetch_top_holders_detail(ca: str, ca_price_usd: float = 0.0) -> list[dict] | None:
    """Returns a list of up to 10 holder dicts with portfolio breakdown.
    Holder % is always fresh; per-wallet portfolio is cached 10 min.
    ca_price_usd: current price of the scanned token (for portfolio sizing)."""
    # ── Step 1: top accounts + total supply ──────────────────────────────────
    async with httpx.AsyncClient(timeout=15) as c:
        r_accts, r_supply = await asyncio.gather(
            c.post(_RPC, json={'jsonrpc':'2.0','id':1,'method':'getTokenLargestAccounts','params':[ca,{'commitment':'confirmed'}]}),
            c.post(_RPC, json={'jsonrpc':'2.0','id':2,'method':'getTokenSupply',          'params':[ca,{'commitment':'confirmed'}]}),
        )
    if r_accts.status_code != 200 or r_supply.status_code != 200:
        return None
    accounts    = (r_accts.json().get('result') or {}).get('value') or []
    supply_info = (r_supply.json().get('result') or {}).get('value') or {}
    supply      = float(supply_info.get('uiAmountString') or supply_info.get('uiAmount') or 0)
    if not accounts or not supply:
        return None

    # ── Step 2: decode token-account → owner ─────────────────────────────────
    addrs = [a['address'] for a in accounts[:15]]
    async with httpx.AsyncClient(timeout=15) as c:
        r2 = await c.post(_RPC, json={
            'jsonrpc':'2.0','id':3,'method':'getMultipleAccounts',
            'params':[addrs, {'encoding':'jsonParsed','commitment':'confirmed'}],
        })
    owners = []
    for info in (r2.json().get('result') or {}).get('value') or []:
        owner = ''
        if info:
            owner = ((((info.get('data') or {}).get('parsed') or {}).get('info') or {})).get('owner', '')
        owners.append(owner)

    # ── Step 3: detect LP/pool owners (owned by non-system program) ──────────
    owner_list = [o for o in owners if o and o not in _BURN]
    async with httpx.AsyncClient(timeout=15) as c:
        r3 = await c.post(_RPC, json={
            'jsonrpc':'2.0','id':4,'method':'getMultipleAccounts',
            'params':[owner_list, {'encoding':'base64','commitment':'confirmed'}],
        })
    lp_owners: set[str] = set()
    for addr, oi in zip(owner_list, (r3.json().get('result') or {}).get('value') or []):
        if oi and oi.get('owner', '') not in (_SYSTEM, ''):
            lp_owners.add(addr)

    # ── Step 4: build top-10 list — include LP pools, exclude only burn ─────
    holders: list[dict] = []
    for acct, owner in zip(accounts, owners):
        if len(holders) >= 10:
            break
        if acct['address'] in _BURN or owner in _BURN or not owner:
            continue
        amount = float(acct.get('uiAmountString') or acct.get('uiAmount') or 0)
        holders.append({'owner': owner, 'pct': amount / supply * 100,
                        'is_lp': owner in lp_owners, 'token_acct': acct['address']})
    if not holders:
        return None

    # ── Step 5: fetch portfolios — LP wallets skipped, others cached ────────
    now = time.time()
    uncached = [h for h in holders
                if not h['is_lp']
                and (h['owner'] not in _WALLET_CACHE
                     or now - _WALLET_CACHE[h['owner']]['ts'] >= _WALLET_TTL)]

    if uncached:
        async with httpx.AsyncClient(timeout=25) as c:
            all_results = await asyncio.gather(
                *[coro for h in uncached
                  for coro in (_get_wallet_tokens(h['owner'], c),
                               _get_sol_balance(h['owner'], c),
                               _get_wallet_activity(h['owner'], h['token_acct'], c),
                               _get_funded_by_cached(h['owner'], c))],
                return_exceptions=True
            )
        for i, h in enumerate(uncached):
            tokens   = all_results[i * 4]
            sol      = all_results[i * 4 + 1]
            activity = all_results[i * 4 + 2]
            funded   = all_results[i * 4 + 3]
            fb, fa   = funded if not isinstance(funded, Exception) else (None, None)
            _WALLET_CACHE[h['owner']] = {
                'tokens':     tokens   if not isinstance(tokens,   Exception) else [],
                'sol':        float(sol) if not isinstance(sol,    Exception) else 0.0,
                'activity':   activity if not isinstance(activity, Exception) else [],
                'funded_by':  fb,
                'funded_at':  fa,
                'ts':         now,
            }
        for k in [k for k, v in _WALLET_CACHE.items() if now - v['ts'] >= _WALLET_TTL * 2]:
            del _WALLET_CACHE[k]

    # ── Step 6: collect unique mints (exclude the token itself) ──────────────
    all_mints: set[str] = {_WSOL}  # always fetch SOL price
    for h in holders:
        if h['is_lp']:
            continue
        for t in _WALLET_CACHE.get(h['owner'], {}).get('tokens', []):
            if t['mint'] != ca:
                all_mints.add(t['mint'])

    # ── Step 7: batch price lookup ────────────────────────────────────────────
    mint_list = list(all_mints)
    price_map: dict[str, dict] = {}
    for i in range(0, len(mint_list), 30):
        try:
            for m, pair in (await fetch_pairs_batch(mint_list[i:i+30])).items():
                price  = float(pair.get('priceUsd') or 0)
                fdv    = float(pair.get('fdv') or pair.get('marketCap') or 0)
                symbol = (pair.get('baseToken') or {}).get('symbol', '?')
                if price:
                    price_map[m] = {'symbol': symbol, 'price': price, 'fdv': fdv}
        except Exception:
            pass

    # ── Step 8: assemble result ───────────────────────────────────────────────
    result = []
    for rank, h in enumerate(holders, 1):
        if h['is_lp']:
            result.append({
                'rank': rank, 'owner': h['owner'],
                'short': f"{h['owner'][:4]}…{h['owner'][-4:]}",
                'pct': h['pct'], 'is_lp': True,
                'portfolio': [], 'total_usd': 0, 'activity': [],
                'funded_by': None, 'funded_at': None,
            })
            continue

        cached    = _WALLET_CACHE.get(h['owner'], {})
        pf        = cached.get('tokens', [])
        sol_bal   = cached.get('sol', 0.0)
        positions = []
        total_usd = 0.0
        for t in pf:
            pm = price_map.get(t['mint'])
            # Use passed-in price for the scanned token itself
            if t['mint'] == ca:
                if ca_price_usd > 0:
                    usd = t['amount'] * ca_price_usd
                    total_usd += usd
                    if usd >= 200:
                        positions.append({'symbol': None, 'usd': usd, 'pct_supply': h['pct']})
                continue
            if not pm:
                continue
            usd = t['amount'] * pm['price']
            total_usd += usd
            if usd < 200:
                continue
            pct_supply = None
            if pm['fdv'] and pm['price']:
                tot = pm['fdv'] / pm['price']
                pct_supply = t['amount'] / tot * 100 if tot else None
            positions.append({'symbol': pm['symbol'], 'usd': usd, 'pct_supply': pct_supply})
        # Add native SOL
        sol_price = price_map.get(_WSOL, {}).get('price', 0)
        sol_usd   = sol_bal * sol_price if sol_price else 0.0
        total_usd += sol_usd
        if sol_usd >= 50:
            positions.append({'symbol': 'SOL', 'usd': sol_usd, 'pct_supply': None})
        positions.sort(key=lambda x: x['usd'], reverse=True)
        result.append({
            'rank':      rank,
            'owner':     h['owner'],
            'short':     f"{h['owner'][:4]}…{h['owner'][-4:]}",
            'pct':       h['pct'],
            'is_lp':     False,
            'portfolio': positions[:4],
            'total_usd': total_usd,
            'activity':  cached.get('activity', []),
            'funded_by': cached.get('funded_by'),
            'funded_at': cached.get('funded_at'),
        })

    return result


async def fetch_holder_count(ca: str) -> int | None:
    """Count non-zero token holders via Helius DAS getTokenAccounts."""
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(_RPC, json={
                'jsonrpc': '2.0', 'id': 1,
                'method': 'getTokenAccounts',
                'params': {
                    'page': 1,
                    'limit': 1000,
                    'displayOptions': {'showZeroBalance': False},
                    'mint': ca,
                },
            })
        if r.status_code != 200:
            return None
        accounts = (r.json().get('result') or {}).get('token_accounts') or []
        return len(accounts) or None
    except Exception:
        return None


async def fetch_holders(ca: str) -> str | None:
    # Step 1: top accounts + supply (separate calls — Helius batch quirk returns null for getTokenSupply)
    async with httpx.AsyncClient(timeout=15) as client:
        r_accts, r_supply = await asyncio.gather(
            client.post(_RPC, json={'jsonrpc': '2.0', 'id': 1, 'method': 'getTokenLargestAccounts', 'params': [ca, {'commitment': 'confirmed'}]}),
            client.post(_RPC, json={'jsonrpc': '2.0', 'id': 2, 'method': 'getTokenSupply',          'params': [ca, {'commitment': 'confirmed'}]}),
        )
    if r_accts.status_code != 200 or r_supply.status_code != 200:
        return None
    accounts    = (r_accts.json().get('result') or {}).get('value') or []
    supply_info = (r_supply.json().get('result') or {}).get('value') or {}
    supply      = float(supply_info.get('uiAmountString') or supply_info.get('uiAmount') or 0)
    if not accounts or not supply:
        return None

    # Step 2: decode owner of each token account
    addrs = [a['address'] for a in accounts]
    async with httpx.AsyncClient(timeout=15) as client:
        r2 = await client.post(_RPC, json={
            'jsonrpc': '2.0', 'id': 3,
            'method': 'getMultipleAccounts',
            'params': [addrs, {'encoding': 'jsonParsed', 'commitment': 'confirmed'}],
        })
    if r2.status_code != 200:
        return None
    infos = (r2.json().get('result') or {}).get('value') or []

    owners = []
    for info in infos:
        owner = ''
        if info:
            owner = ((info.get('data') or {}).get('parsed') or {}).get('info', {}).get('owner', '')
        owners.append(owner)

    # Step 3: fetch owner accounts — LP pool PDAs are owned by AMM programs,
    # real wallets are owned by System Program. No static list needed.
    owner_list = [o for o in owners if o and o not in _BURN]
    async with httpx.AsyncClient(timeout=15) as client:
        r3 = await client.post(_RPC, json={
            'jsonrpc': '2.0', 'id': 4,
            'method': 'getMultipleAccounts',
            'params': [owner_list, {'encoding': 'base64', 'commitment': 'confirmed'}],
        })
    if r3.status_code != 200:
        return None
    owner_infos = (r3.json().get('result') or {}).get('value') or []

    lp_owners = set()
    for addr, oi in zip(owner_list, owner_infos):
        if oi and oi.get('owner', '') not in (_SYSTEM, ''):
            lp_owners.add(addr)

    total_pct = 0.0
    counted   = 0
    for acct, owner in zip(accounts, owners):
        if counted >= 10:
            break
        addr = acct['address']
        if addr in _BURN or owner in _BURN or not owner:
            continue
        if owner in lp_owners:
            continue
        amount = float(acct.get('uiAmountString') or acct.get('uiAmount') or 0)
        total_pct += amount / supply * 100
        counted += 1

    return f'{total_pct:.2f}%' if counted else None


# Boost durations in seconds: amounts <= 50 last 12h, >= 100 last 24h
_BOOST_TTL = {10: 43200, 30: 43200, 50: 43200, 100: 86400, 500: 86400}

def _boost_active(b: dict) -> bool:
    ttl     = _BOOST_TTL.get(int(b.get('amount', 0)), 43200)
    paid_ts = int(b.get('paymentTimestamp', 0)) / 1000  # ms → s
    return (time.time() - paid_ts) < ttl


async def fetch_orders(ca: str) -> dict:
    """Returns order/boost info from DexScreener orders API."""
    _empty = {'dex_paid': False, 'cto': False, 'token_profile_ts': 0, 'cto_ts': 0,
              'latest_boost_ts': 0, 'latest_boost_amount': 0, 'boost_total': 0}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(f'https://api.dexscreener.com/orders/v1/solana/{ca}')
        if r.status_code != 200:
            return _empty
        data      = r.json()
        orders    = data.get('orders') or []
        boosts    = data.get('boosts') or []
        tp_order  = next((o for o in orders if o.get('type') == 'tokenProfile'      and o.get('status') == 'approved'), None)
        cto_order = next((o for o in orders if o.get('type') == 'communityTakeover' and o.get('status') == 'approved'), None)
        # latest_boost_ts tracks the newest payment ever (for change detection in alerts)
        latest         = max(boosts, key=lambda b: int(b.get('paymentTimestamp', 0))) if boosts else None
        active_boosts  = [b for b in boosts if _boost_active(b)]
        return {
            'dex_paid':            tp_order  is not None,
            'cto':                 cto_order is not None,
            'token_profile_ts':    int(tp_order['paymentTimestamp'])  if tp_order  else 0,
            'cto_ts':              int(cto_order['paymentTimestamp'])  if cto_order else 0,
            'latest_boost_ts':     int(latest['paymentTimestamp'])     if latest    else 0,
            'latest_boost_amount': int(latest.get('amount', 0))        if latest    else 0,
            'boost_total':         sum(int(b.get('amount', 0)) for b in active_boosts),
        }
    except Exception:
        return _empty


async def fetch_ad(ca: str) -> dict | None:
    """Returns the tokenAd entry for this CA if currently running, else None."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get('https://api.dexscreener.com/ads/latest/v1')
        if r.status_code != 200:
            return None
        for entry in (r.json() or []):
            if (entry.get('type') == 'tokenAd'
                    and entry.get('tokenAddress', '').lower() == ca.lower()):
                return entry
        return None
    except Exception:
        return None


async def fetch_pairs_batch(cas: list[str]) -> dict[str, dict]:
    """Fetch up to 30 CAs in one DexScreener call. Returns {ca: best_pair_by_liquidity}."""
    joined = ','.join(cas[:30])
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(f'https://api.dexscreener.com/latest/dex/tokens/{joined}')
        if r.status_code != 200:
            return {}
    except Exception:
        return {}
    result: dict[str, dict] = {}
    for pair in (r.json().get('pairs') or []):
        ca = (pair.get('baseToken') or {}).get('address', '')
        if not ca:
            continue
        liq = float((pair.get('liquidity') or {}).get('usd') or 0)
        if ca not in result or liq > float((result[ca].get('liquidity') or {}).get('usd') or 0):
            result[ca] = pair
    return result


async def fetch_ath(ca: str, pair_addr: str = '') -> dict | None:
    """Returns {'price': float (USD), 'timestamp': int (unix)} for the ATH candle, or None.
    Uses pair_addr (from DexScreener) directly as the GeckoTerminal pool address when provided,
    otherwise falls back to the GeckoTerminal token-pools lookup."""
    gt      = 'https://api.geckoterminal.com/api/v2'
    headers = {'Accept': 'application/json'}

    pa = pair_addr

    if not pa:
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                r_pools = await client.get(
                    f'{gt}/networks/solana/tokens/{ca}/pools',
                    params={'sort': 'h24_volume_usd_liquidity_score', 'page': 1},
                    headers=headers
                )
            if r_pools.status_code == 200:
                pools = r_pools.json().get('data') or []
                pa = (pools[0].get('attributes') or {}).get('address', '') if pools else ''
        except Exception:
            pass

    if not pa:
        return None

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r_h, r_d = await asyncio.gather(
                client.get(f'{gt}/networks/solana/pools/{pa}/ohlcv/hour',
                           params={'limit': 720,  'currency': 'usd'}, headers=headers),
                client.get(f'{gt}/networks/solana/pools/{pa}/ohlcv/day',
                           params={'limit': 1000, 'currency': 'usd'}, headers=headers),
            )
    except Exception:
        return None

    candles = []
    for r in (r_h, r_d):
        if r.status_code == 200:
            candles += ((r.json().get('data') or {}).get('attributes') or {}).get('ohlcv_list') or []

    if not candles:
        return None
    ath_c    = max(candles, key=lambda c: float(c[2]))
    atl_pool = [c for c in candles if float(c[3]) > 0]
    atl_c    = min(atl_pool, key=lambda c: float(c[3])) if atl_pool else None
    result   = {'price': float(ath_c[2]), 'timestamp': int(ath_c[0])}
    if atl_c:
        result['atl_price']     = float(atl_c[3])
        result['atl_timestamp'] = int(atl_c[0])
    return result


# ── Formatters ───────────────────────────────────────────────────────────────

def _usd(n) -> str:
    if n is None:
        return 'N/A'
    n = float(n)
    if n >= 1_000_000_000:
        return f'${n/1_000_000_000:.2f}B'
    if n >= 1_000_000:
        return f'${n/1_000_000:.2f}M'
    if n >= 1_000:
        return f'${n/1_000:.2f}K'
    return f'${n:.2f}'

def _age(ts_ms) -> str:
    if not ts_ms:
        return 'N/A'
    secs = int(time.time()) - int(ts_ms / 1000)
    if secs < 3600:
        return f'{secs // 60}m'
    if secs < 86400:
        return f'{secs // 3600}h {(secs % 3600) // 60}m'
    return f'{secs // 86400}d {(secs % 86400) // 3600}h'

def _pc(v) -> str:
    return f'{float(v):+.2f}%' if v is not None else '–'

def _short(addr: str) -> str:
    return f'{addr[:4]}…{addr[-4:]}' if len(addr) > 8 else addr

def _solscan(addr: str, kind='account') -> str:
    return f'<a href="https://solscan.io/{kind}/{addr}">{_short(addr)}</a>'

def _find_risk(risks, *keywords):
    for r in risks:
        name = r.get('name', '').lower()
        if any(k in name for k in keywords):
            return r
    return None


# ── Build card ───────────────────────────────────────────────────────────────

def build_call(pair: dict, rug: dict, mention: str, top10: str | None = None, call_mcap: float | None = None, narrative: str = '') -> tuple[str, str | None]:
    token  = pair.get('baseToken') or {}
    name   = token.get('name', 'Unknown')
    symbol = token.get('symbol', '?')
    ca     = token.get('address', '')

    mc    = _usd(pair.get('marketCap') or pair.get('fdv'))
    price = pair.get('priceUsd', 'N/A')
    liq   = _usd((pair.get('liquidity') or {}).get('usd'))
    vol24 = _usd((pair.get('volume') or {}).get('h24'))

    pc       = pair.get('priceChange') or {}
    pc24h    = pc.get('h24')

    txns  = pair.get('txns') or {}
    t1h   = txns.get('h1') or {}
    b1h   = t1h.get('buys', 0)
    s1h   = t1h.get('sells', 0)
    tot1h = b1h + s1h
    pct1h = f'{b1h/tot1h*100:.1f}%' if tot1h else '–'

    # Pair address + pump.fun detection
    pair_addr = pair.get('pairAddress', '')
    is_pump   = (pair.get('dexId', '').lower() in ('pumpfun', 'pump-fun', 'pump')
                 or ca.lower().endswith('pump'))
    pump_flag = ' ✅' if is_pump else ''

    # Socials
    info    = pair.get('info') or {}
    webs    = info.get('websites') or []
    socs    = info.get('socials') or []
    image   = info.get('imageUrl')

    SOCIAL_LABELS = {
        'twitter':  'X',
        'telegram': 'Telegram',
        'discord':  'Discord',
        'youtube':  'YouTube',
        'website':  'Web',
        'github':   'GitHub',
    }
    social_links = []
    if webs:
        social_links.append(f'<a href="{webs[0]["url"]}">Web</a>')
    for s in socs:
        label = SOCIAL_LABELS.get(s.get('type', ''), s.get('type', 'Link').capitalize())
        social_links.append(f'<a href="{s["url"]}">{label}</a>')

    # DexScreener chart
    dex_url = pair.get('url')

    # DEX paid (profile update) vs boosts (separate)
    boosts      = pair.get('boosts') or {}
    boost_count = int(boosts.get('active', 0))
    dex_paid    = bool(info.get('header') or info.get('description')) or boost_count > 0

    # Rugcheck
    score       = rug.get('score')
    top_holders = rug.get('topHolders') or []
    creator     = rug.get('creator') or ''
    risks       = rug.get('risks') or []

    top10_risk   = _find_risk(risks, 'top 10', 'top10', 'holder')
    bundled_risk = _find_risk(risks, 'bundle', 'concentrated supply')

    # Collect LP/pool addresses from Rugcheck markets + known burn addresses
    markets = rug.get('markets') or []
    _EXCLUDE = {
        pair_addr,
        '1nc1nerator11111111111111111111111111111111',
        '11111111111111111111111111111111',
    }
    for m in markets:
        for key in ('pubkey', 'liquidityA', 'liquidityB', 'marketAuthority'):
            v = m.get(key, '')
            if v:
                _EXCLUDE.add(v)
    _EXCLUDE.discard('')

    filtered = [
        h for h in top_holders
        if h.get('owner', h.get('address', '')) not in _EXCLUDE
        and h.get('address', '') not in _EXCLUDE
    ]

    if top10:
        top10_val = top10
    elif filtered:
        top10_val = f'{sum(float(h.get("pct", 0)) for h in filtered[:10]):.2f}%'
    elif top10_risk:
        top10_val = top10_risk.get('value')
    else:
        top10_val = None
    bundled_val = bundled_risk.get('value') if bundled_risk else None

    # Each danger risk = -2pts, each warn = -1pt
    deductions  = sum(2 if r.get('level') == 'danger' else (1 if r.get('level') == 'warn' else 0) for r in risks)
    audit_score = max(0, 10 - deductions) if risks is not None else None

    # ── Assemble ────────────────────────────────────────────────────────────
    L = []

    L.append(f'{_em("rat","🐀")} <b>{name}</b> (${symbol})\n')

    # Token Stats
    L.append(f'{_em("stats","📊")} <b>Token Stats</b>')
    L.append(f'{_em("row","🔹")} MC:  {mc}')
    L.append(f'{_em("row","🔹")} USD: {price} ({_pc(pc24h)})')
    L.append(f'{_em("row","🔹")} LIQ: {liq}')
    L.append(f'{_em("row","🔹")} VOL: {vol24} (24h)')
    L.append(f'{_em("row","🔹")} 1H:  B {b1h} / S {s1h} ({pct1h})')
    if pair_addr:
        L.append(f'{_em("row","🔹")} P:   {_solscan(pair_addr)}{pump_flag}')
    if creator:
        L.append(f'{_em("dev","🔸")} DEV: {_solscan(creator)}')
    elif pair_addr:
        L[-1] = L[-1].replace(_em("row","🔹"), _em("dev","🔸"), 1)

    # Socials
    if social_links:
        L.append(f'\n{_em("socials","🔗")} <b>Socials</b>')
        L.append(f'{_em("dev","🔸")} ' + ' • '.join(social_links))

    # Security (no header)
    sec = []
    if dex_paid:
        sec.append(f'{_em("dex_yes","✅")} DEX [PAID — {boost_count} boost{"s" if boost_count != 1 else ""}]')
    else:
        sec.append(f'{_em("dex_no","❌")} DEX [NOT PAID]')
    if top10_val:
        sec.append(f'{_em("ca","📋")} Top 10 Holders [{top10_val}]')
    if bundled_val:
        sec.append(f'{_em("ca","📋")} Bundled [{bundled_val}]')
    if sec:
        L.append('')
        for sl in sec:
            L.append(sl)

    L.append(f'\n<code>{ca}</code>')
    if call_mcap:
        curr_raw = float(pair.get('marketCap') or pair.get('fdv') or 0)
        mult     = curr_raw / call_mcap if curr_raw else 1.0
        mult_str = f' ({mult:.1f}x)' if mult >= 1.01 else ''
        L.append(f'\n<b>Call by {mention} at {_usd(call_mcap)} mcap{mult_str}</b>')
    else:
        L.append(f'\n<b>Call by {mention} at {mc} mcap</b>')
    if narrative:
        L.append(f'\n<i>Message by {mention}:</i>\n{html.escape(narrative)}')
    L.append(f'\n{_em("ad","🐀")} <a href="https://ratrepublic.fun/cleanup">Reclaim your SOL</a>')

    return '\n'.join(L), image, ca, pair_addr


def build_trade_links(ca: str, pair_addr: str) -> dict:
    return {
        'Axiom':    f'https://axiom.trade/t/{ca}/@rrepublic',
        'Trojan':   f'https://trojan.com/terminal?token={ca}&pool={pair_addr}&ref=ratrepublic',
        'GMGN':     f'https://gmgn.ai/sol/token/rrepublic_{ca}',
        'Photon':   f'https://photon-sol.tinyastro.io/en/r/@ratrepublic/{pair_addr}',
        'Terminal': f'https://trade.padre.gg/trade/solana/{ca}?rk=ratrepublic',
    }
