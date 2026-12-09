#!/usr/bin/env python3
"""Envios por transportadora x tickets — base do % no gráfico "Tickets por Transportadora".

Regra (definida pelo Davi em 09/12/2026): o % de cada transportadora é calculado pelo
MÊS DO PEDIDO (coorte): tickets ligados a pedidos de um mês ÷ pedidos daquela
transportadora no mesmo mês. Assim cada problema é comparado com o envio que o gerou.

Gera/atualiza envios-transp.json na raiz do repo:
- enviosMes {AAAA-MM: {transportadora: nº de pedidos}}: pedidos do KONDADO
  (tinyerp_pedidos_detalhes) com situação Aprovado, Preparando envio, Faturado,
  Pronto para envio, Enviado ou Entregue, pela data do pedido (col. BM).
  Transportadora = nome_transportador (col. AZ); se vazio, forma_frete (col. AQ).
  ⚠️ O KONDADO apaga pedidos antigos (~3+ meses). Só o mês atual e o anterior são
  recalculados; meses mais antigos ficam CONGELADOS para sempre, com cópia em
  historico/envios-transp-AAAA-MM.json.
- tickets {nº do ticket: [AAAA-MM do pedido, transportadora do pedido]}: cada ticket do
  Octadesk (aba Tickets, pedido na col. AF) é ligado ao pedido no KONDADO pelo número
  (canal, ecommerce, interno). Uma vez ligado, fica gravado para sempre, mesmo depois
  que o pedido sumir do KONDADO. Tickets ainda não ligados são tentados de novo a
  cada execução.

Proteção: o KONDADO esvazia e recarrega a aba durante a sincronização (~2 min). O script
espera a contagem de linhas estabilizar e não grava nada se a aba vier incompleta.

Uso: python3 scripts/envios_transp_update.py [caminho/envios-transp.json]
"""
import json, os, re, sys, time, unicodedata, urllib.request, urllib.parse
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

KEY = 'AIzaSyCpFaibN_ct8r2ywjIlKByvZkxok5ytqXI'  # chave pública já usada pelo dashboard
KONDADO = '1d4ORz_TloSJPBq8LZMrbD7YoPZSUFONExKg1heEBFrU'
OCTA = '16nUZLpa4miVkz1asgCs8FoC8VPFP5VDlWmWRLgaR-Aw'
ABA = 'tinyerp_pedidos_detalhes'
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, 'envios-transp.json')
SITUACOES_OK = {'aprovado', 'preparando envio', 'faturado', 'pronto para envio', 'enviado', 'entregue'}

# nome no pedido (minúsculo, sem acento, por trecho) → nome usado nos tickets do Octadesk
CANON = [
    ('brasil web', 'Brasil Web'),
    ('rio express', 'Rio Express'),
    ('alfa transp', 'Alfa Transportes'),
    ('mercado envios', 'Mercado Envios'),
    ('coleta normal', 'Mercado Envios'),
    ('tex courier', 'Total Express'),
    ('total express', 'Total Express'),
    ('servico expresso', 'Total Express'),
    ('tecmar', 'Tecmar'),
    ('atual', 'Atual'),
    ('m.m.a', 'MMA'),
    ('mma', 'MMA'),
    ('jamef', 'Jamef'),
    ('tnt', 'TNT'),
    ('trilog', 'Trilog'),
    ('recoli', 'Recolí'),
    ('correios', 'Correios'),
]


def norm(s):
    s = unicodedata.normalize('NFD', (s or '').strip().lower())
    return ''.join(c for c in s if unicodedata.category(c) != 'Mn')


def canon(nome, frete):
    for src in (nome, frete):
        n = norm(src)
        if not n:
            continue
        for k, v in CANON:
            if k in n:
                return v
    return ''  # pessoa física, cliente retira, vazio → não entra


def api(path):
    url = f'https://sheets.googleapis.com/v4/spreadsheets/{path}{"&" if "?" in path else "?"}key={KEY}'
    with urllib.request.urlopen(url, timeout=180) as r:
        return json.load(r)


def linhas_aba():
    return len(api(f'{KONDADO}/values/{urllib.parse.quote(ABA + "!A:A")}').get('values', []))


def ler_colunas(cols):
    q = '&'.join('ranges=' + urllib.parse.quote(f'{ABA}!{c}:{c}') for c in cols)
    d = api(f'{KONDADO}/values:batchGet?majorDimension=COLUMNS&{q}')
    return [(v.get('values') or [[]])[0] for v in d['valueRanges']]


def ym_us(s):  # M/D/AAAA
    m = re.match(r'(\d{1,2})/(\d{1,2})/(\d{4})', s or '')
    return f'{m[3]}-{int(m[1]):02d}' if m else None


def main():
    try:
        prev = json.load(open(OUT, encoding='utf-8'))
    except FileNotFoundError:
        prev = {}
    minimo = int(prev.get('linhasKondado', 0) * 0.9) or 20000

    # 1) espera a aba estabilizar (sincronização do KONDADO esvazia e recarrega)
    a = linhas_aba()
    for _ in range(12):
        time.sleep(30)
        b = linhas_aba()
        if a == b and b >= minimo:
            break
        a = b
    else:
        print(f'ABORTADO: aba {ABA} instável/incompleta ({a} linhas, mínimo {minimo}). Nada gravado.')
        sys.exit(2)

    cols = ler_colunas(['AB', 'AC', 'AQ', 'AZ', 'BI', 'BJ', 'BK', 'BM'])
    n = max(len(c) for c in cols)
    if n < minimo:
        print(f'ABORTADO: leitura veio com {n} linhas (mínimo {minimo}). Nada gravado.')
        sys.exit(2)
    g = lambda j, i: cols[j][i].strip() if i < len(cols[j]) and cols[j][i] else ''

    hoje = date.fromisoformat(os.environ['PV_HOJE']) if os.environ.get('PV_HOJE') else datetime.now(ZoneInfo('America/Sao_Paulo')).date()
    m_atual = hoje.strftime('%Y-%m')
    m_ant = (hoje.replace(day=1) - timedelta(days=1)).strftime('%Y-%m')
    VIVOS = {m_atual, m_ant}

    envios_novos, pedido_info = {}, {}
    meses_vistos = {}
    for i in range(1, n):
        ym = ym_us(g(7, i))
        if not ym:
            continue
        meses_vistos[ym] = meses_vistos.get(ym, 0) + 1
        tr = canon(g(3, i), g(2, i))
        info = [ym, tr]
        for j in (0, 1, 4, 5):  # nº canal, nº ecommerce, nº interno, nº ecommerce (pedido)
            k = g(j, i)
            if k:
                pedido_info[k] = info
        if norm(g(6, i)) not in SITUACOES_OK or not tr:
            continue
        envios_novos.setdefault(ym, {})
        envios_novos[ym][tr] = envios_novos[ym].get(tr, 0) + 1

    envios = {m: dict(v) for m, v in prev.get('enviosMes', {}).items()}
    congelados = set(prev.get('mesesCongelados', []))
    # 1ª execução: grava todos os meses completos que o KONDADO ainda tem (o mais antigo
    # costuma estar cortado, então fica de fora)
    if not envios:
        meses = sorted(meses_vistos)
        for ym in meses[1:]:
            envios[ym] = dict(sorted(envios_novos.get(ym, {}).items()))
    for ym in VIVOS:
        if ym in envios_novos or ym in envios:
            envios[ym] = dict(sorted(envios_novos.get(ym, {}).items()))
    os.makedirs(os.path.join(os.path.dirname(os.path.abspath(OUT)), 'historico'), exist_ok=True)
    for ym in sorted(envios):
        if ym not in VIVOS and ym not in congelados:
            congelados.add(ym)
            with open(os.path.join(os.path.dirname(os.path.abspath(OUT)), 'historico', f'envios-transp-{ym}.json'), 'w', encoding='utf-8') as f:
                json.dump({'mes': ym, 'congeladoEm': hoje.isoformat(), 'envios': envios[ym]}, f, ensure_ascii=False, separators=(',', ':'))

    # 2) liga tickets do Octadesk ao pedido (permanente)
    tickets = dict(prev.get('tickets', {}))
    t = api(f'{OCTA}/values/{urllib.parse.quote("Tickets!A:AF")}').get('values', [])
    novos = sem = 0
    for r in t[1:]:
        num = r[0].strip() if r else ''
        ped = r[31].strip() if len(r) > 31 and r[31] else ''
        if not num or num in tickets or not ped:
            continue
        info = pedido_info.get(ped) or pedido_info.get(ped.rstrip('-'))
        if info:
            tickets[num] = info
            novos += 1
        else:
            sem += 1

    agora = datetime.now(ZoneInfo('America/Sao_Paulo'))
    out = {
        'versao': 1,
        'regra': '% = tickets ligados a pedidos do mês ÷ pedidos da transportadora no mesmo mês (data do pedido)',
        'updatedAt': agora.isoformat(timespec='seconds'),
        'linhasKondado': n,
        'enviosMes': dict(sorted(envios.items())),
        'mesesCongelados': sorted(congelados),
        'tickets': dict(sorted(tickets.items())),
    }
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, separators=(',', ':'))
    print(f'OK {agora:%d/%m/%Y %H:%M} · {n} linhas no KONDADO · meses {", ".join(sorted(envios))} · '
          f'tickets ligados {len(tickets)} (+{novos} hoje, {sem} sem pedido no KONDADO)')


if __name__ == '__main__':
    main()
