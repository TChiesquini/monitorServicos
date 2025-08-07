# app.py completo com gráfico manual (corrigido)

from flask import Flask, render_template, request, jsonify, redirect, url_for, send_from_directory
from waitress import serve
import plotly.graph_objs as go
import plotly.offline as pyo
import psutil
import logging
import json
import os
import unicodedata
import win32service
import win32serviceutil
import pywintypes
import threading
import time
import subprocess
from datetime import datetime
import pandas as pd
from collections import defaultdict
from ldap3 import Server, Connection, NTLM, ALL

# Corrige erro de MD4 em Python >= 3.12
try:
    import hashlib
    import Crypto.Hash.MD4
    hashlib.md4 = lambda data=b'': Crypto.Hash.MD4.new(data)
except Exception:
    pass

app = Flask(__name__)
app.secret_key = 'sua_chave_super_secreta'

# Caminho absoluto para log
LOG_PATH = os.path.join(os.path.dirname(__file__), 'servico_monit.log')
logging.basicConfig(
    filename=LOG_PATH,
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)

# Configs e arquivos auxiliares
USUARIOS_ARQUIVO = 'usuarios.json'
CONFIG_ARQUIVO = 'config.json'
STATUS_ARQUIVO = 'status_servicos.json'
HISTORICO_ARQUIVO = 'historico_consumo.json'
HISTORICO_STATUS_ARQUIVO = 'historico_status.json'
TELEGRAM_TOKEN = '8017136912:AAEami8Pts3j8LuEsYhtD0Fum0s9KnnQ2yQ'
TELEGRAM_CHAT_ID = '-4731826334'
REINICIAR_AUTOMATICO = True
ALERTA_MEMORIA_ENVIADO = False
DOMINIO = 'SIMEC'
SERVIDOR_AD = '10.18.23.25'

# Auxiliares

def carregar_configuracao():
    if os.path.exists(CONFIG_ARQUIVO):
        with open(CONFIG_ARQUIVO, 'r') as f:
            return json.load(f)
    return {"reiniciar_automatico": True}

def salvar_configuracao(config):
    with open(CONFIG_ARQUIVO, 'w') as f:
        json.dump(config, f, indent=2)

config = carregar_configuracao()
REINICIAR_AUTOMATICO = config.get("reiniciar_automatico", True)

def normalizar(texto):
    return unicodedata.normalize('NFKD', texto).encode('ASCII', 'ignore').decode('utf-8').strip().lower()

def autenticar_ad(usuario, senha=''):
    try:
        servidor = Server(SERVIDOR_AD, get_info=ALL)
        usuario_completo = f"{DOMINIO}\\{usuario}"
        conn = Connection(servidor, user=usuario_completo, password=senha, authentication=NTLM, auto_bind=True)
        conn.search('DC=simec,DC=local', f'(sAMAccountName={usuario})', attributes=['displayName'])
        nome_completo = conn.entries[0]['displayName'].value if conn.entries else usuario
        conn.unbind()
        return nome_completo
    except Exception as e:
        logging.warning(f"Falha ao autenticar ou obter nome do AD para {usuario}: {e}")
        return usuario

def enviar_mensagem_telegram(token, chat_id, mensagem):
    try:
        import requests
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {"chat_id": chat_id, "text": mensagem, "parse_mode": "HTML"}
        r = requests.post(url, data=payload, timeout=10)
        r.raise_for_status()
        logging.info(f"Mensagem enviada para Telegram: {mensagem}")
    except Exception as e:
        logging.error(f"Erro ao enviar mensagem para Telegram: {e}")

def obter_pid_servico(service_name):
    try:
        hscm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
        hsvc = win32service.OpenService(hscm, service_name, win32service.SERVICE_QUERY_STATUS)
        status = win32service.QueryServiceStatusEx(hsvc)
        return status['ProcessId']
    except Exception as e:
        logging.warning(f'Erro ao obter PID do serviço {service_name}: {e}')
        return None

def obter_consumo_por_servico(service_name):
    try:
        pid = obter_pid_servico(service_name)
        if pid:
            proc = psutil.Process(pid)
            mem_mb = proc.memory_info().rss / (1024 ** 2)
            return {'pid': pid, 'exe': proc.exe(), 'memoria_mb': round(mem_mb, 2)}
    except Exception as e:
        logging.warning(f'Erro ao obter info do serviço {service_name}: {e}')
    return {'pid': '-', 'exe': '-', 'memoria_mb': '-'}

def carregar_status_anterior():
    if not os.path.exists(STATUS_ARQUIVO):
        return {}
    with open(STATUS_ARQUIVO, 'r', encoding='utf-8') as f:
        try:
            return json.load(f)
        except json.JSONDecodeError:
            return {}

def salvar_status_atual(statuses):
    with open(STATUS_ARQUIVO, 'w', encoding='utf-8') as f:
        json.dump(statuses, f, indent=2)

def carregar_historico():
    if not os.path.exists(HISTORICO_ARQUIVO):
        return defaultdict(list)
    with open(HISTORICO_ARQUIVO, 'r', encoding='utf-8') as f:
        try:
            return defaultdict(list, json.load(f))
        except json.JSONDecodeError:
            return defaultdict(list)

def salvar_historico(historico):
    with open(HISTORICO_ARQUIVO, 'w', encoding='utf-8') as f:
        json.dump(dict(historico), f, indent=2)

def carregar_historico_status():
    if not os.path.exists(HISTORICO_STATUS_ARQUIVO):
        return []
    with open(HISTORICO_STATUS_ARQUIVO, 'r') as f:
        try:
            return json.load(f)
        except json.JSONDecodeError:
            return []

def salvar_historico_status(historico):
    if len(historico) > 100:
        historico = historico[-100:]
    with open(HISTORICO_STATUS_ARQUIVO, 'w') as f:
        json.dump(historico, f, indent=2)

def adicionar_ao_historico(service_name, memoria_mb):
    historico = carregar_historico()
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    
    if len(historico[service_name]) >= 100:
        historico[service_name].pop(0)
    
    historico[service_name].append({
        'timestamp': timestamp,
        'memoria_mb': memoria_mb if memoria_mb != '-' else 0
    })
    
    salvar_historico(historico)
    return historico

def listar_servicos_totvs():
    servicos_encontrados = []
    SC_MANAGER_ENUMERATE_SERVICE = 0x0004

    nomes_ignorados = [
        normalizar("032- Totvs P12 | Producao Portais Web - Vendas (6134)"),
        normalizar("951- Totvs P12 | Central Atualizacoes (2245)"),
        normalizar("600- Broker_Master (16100)"),
        normalizar("024- Totvs P12 | Producao Schedule (6135)")
    ]
    trechos_aceitos = [
        normalizar("totvs"),
        normalizar("neogridclient_cia_prd"),
        normalizar("datago2")
    ]

    status_anterior = carregar_status_anterior()
    status_atual = {}
    historico_status = carregar_historico_status()

    try:
        hscm = win32service.OpenSCManager(None, None, SC_MANAGER_ENUMERATE_SERVICE)
        statuses = win32service.EnumServicesStatus(hscm)

        for (service_name, display_name, status) in statuses:
            display_name_normalizado = normalizar(display_name)
            # if ("totvs" in display_name.lower()) or ("neogridclient_cia_prd" in display_name.lower()):
            if any(trecho in display_name_normalizado for trecho in trechos_aceitos):
                nome_normalizado = normalizar(display_name)
                if nome_normalizado in nomes_ignorados:
                    continue

                try:
                    hsvc = win32service.OpenService(hscm, service_name, win32service.SERVICE_QUERY_CONFIG)
                    config = win32service.QueryServiceConfig(hsvc)
                    tipo_inicio = config[1]
                    win32service.CloseServiceHandle(hsvc)

                    if tipo_inicio != 2:
                        continue

                    estado = win32serviceutil.QueryServiceStatus(service_name)[1]
                    status_str = 'Rodando' if estado == win32service.SERVICE_RUNNING else 'Parado'

                    consumo = obter_consumo_por_servico(service_name) or {
                        'pid': '-',
                        'exe': '-',
                        'memoria_mb': '-'
                    }

                    if status_str == 'Rodando' and consumo['memoria_mb'] != '-':
                        adicionar_ao_historico(service_name, consumo['memoria_mb'])

                    servico_info = {
                        'nome_servico': service_name,
                        'nome_exibicao': display_name,
                        'status': status_str,
                        'inicio': 'Automático',
                        'pid': consumo['pid'],
                        'exe': os.path.basename(consumo['exe']) if consumo['exe'] != '-' else '-',
                        'memoria_mb': consumo['memoria_mb'],
                        'historico': carregar_historico().get(service_name, [])
                    }

                    servicos_encontrados.append(servico_info)
                    status_atual[service_name] = status_str

                    if REINICIAR_AUTOMATICO and status_str == 'Parado' and status_anterior.get(service_name) == 'Rodando':
                        if reiniciar_servico(service_name):
                            servico_info['status'] = 'Reiniciando...'
                            status_atual[service_name] = 'Rodando'

                except Exception as e:
                    logging.warning(f"Erro ao processar serviço {display_name}: {e}")

    except Exception as e:
        logging.error(f"Erro ao listar serviços Totvs: {e}")
        return []

    for svc in servicos_encontrados:
        nome = svc['nome_servico']
        status_novo = svc['status']
        status_velho = status_anterior.get(nome)

        if status_velho != status_novo:
            evento = {
                'servico': nome,
                'nome_exibicao': svc['nome_exibicao'],
                'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'status_anterior': status_velho,
                'status_novo': status_novo
            }
            historico_status.append(evento)

            if status_novo == 'Parado':
                mensagem = (
                    f"⚠️ <b>Alerta de Serviço Parado</b>\n\n"
                    f"<b>Nome:</b> {svc['nome_exibicao']}\n"
                    f"<b>Serviço:</b> {nome}\n"
                    f"<b>Status:</b> ❌ Parado"
                )
                enviar_mensagem_telegram(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, mensagem)
            elif status_novo == 'Rodando' and status_velho == 'Parado':
                mensagem = (
                    f"✅ <b>Serviço Reiniciado</b>\n\n"
                    f"<b>Nome:</b> {svc['nome_exibicao']}\n"
                    f"<b>Serviço:</b> {nome}\n"
                    f"<b>Status:</b> ✔️ Rodando"
                )
                enviar_mensagem_telegram(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, mensagem)

    salvar_status_atual(status_atual)
    salvar_historico_status(historico_status)
    return sorted(servicos_encontrados, key=lambda x: x['memoria_mb'] if isinstance(x['memoria_mb'], (int, float)) else 0, reverse=True)

def reiniciar_servico(service_name):
    try:
        win32serviceutil.RestartService(service_name)
        logging.info(f"Serviço {service_name} reiniciado com sucesso")
        return True
    except pywintypes.error as e:
        logging.error(f"Erro ao reiniciar serviço {service_name}: {e}")
        return False

def iniciar_servico(service_name):
    try:
        win32serviceutil.StartService(service_name)
        logging.info(f"Serviço {service_name} iniciado com sucesso")
        return True
    except Exception as e:
        logging.error(f"Erro ao iniciar serviço {service_name}: {e}")
        return False

def parar_servico(service_name):
    try:
        win32serviceutil.StopService(service_name)
        logging.info(f"Serviço {service_name} parado com sucesso")
        return True
    except Exception as e:
        logging.error(f"Erro ao parar serviço {service_name}: {e}")
        return False

def verificar_alerta_memoria():
    """
    Envia alerta quando memória ≥ 90 % e, nessa condição,
    reinicia o serviço com maior consumo. Só dispara
    novamente depois que o uso cair para < 85 %.
    """
    global ALERTA_MEMORIA_ENVIADO

    mem = psutil.virtual_memory()
    uso_percentual = mem.percent

    if uso_percentual >= 90 and not ALERTA_MEMORIA_ENVIADO:
        mensagem = (
            f"⚠️ <b>Alerta de Memória Alta</b>\n\n"
            f"💻 <b>Servidor:</b> {os.getenv('COMPUTERNAME') or 'Servidor'}\n"
            f"📊 <b>Uso de Memória:</b> {uso_percentual:.2f}%\n\n"
            f"🔄 Tentando reiniciar o serviço TOTVS que mais consome memória..."
        )
        enviar_mensagem_telegram(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, mensagem)
        ALERTA_MEMORIA_ENVIADO = True

        # Reinicia em thread separada para não travar o loop
        threading.Thread(target=reiniciar_servico_mais_pesado, daemon=True).start()

    elif uso_percentual < 85 and ALERTA_MEMORIA_ENVIADO:
        ALERTA_MEMORIA_ENVIADO = False

def verificar_e_reiniciar_servicos_parados():
    if not REINICIAR_AUTOMATICO:
        return
    servicos = listar_servicos_totvs()
    for svc in servicos:
        if svc['status'] == 'Parado':
            logging.info(f"Tentando reiniciar serviço parado: {svc['nome_exibicao']}")
            reiniciar_servico(svc['nome_servico'])

def monitoramento_background():
    while True:
        listar_servicos_totvs()
        if REINICIAR_AUTOMATICO:
            verificar_e_reiniciar_servicos_parados()
        time.sleep(10)

def gerar_grafico_status():
    historico = carregar_historico_status()
    
    eventos_por_servico = {}
    for evento in historico:
        nome = evento['nome_exibicao']
        if nome not in eventos_por_servico:
            eventos_por_servico[nome] = []
        eventos_por_servico[nome].append(evento)
    
    fig = go.Figure()
    
    cores = {'Rodando': '#2ECC40', 'Parado': '#FF4136', 'Reiniciando...': '#FF851B'}
    
    for servico, eventos in eventos_por_servico.items():
        x = [e['timestamp'] for e in eventos]
        y = [e['status_novo'] for e in eventos]
        texto = [f"De: {e['status_anterior'] or 'N/A'}<br>Para: {e['status_novo']}<br>Em: {e['timestamp']}" for e in eventos]
        
        fig.add_trace(go.Scatter(
            x=x,
            y=[servico]*len(x),
            mode='markers',
            marker=dict(
                size=12,
                color=[cores.get(status, '#0074D9') for status in y],
                line=dict(width=2, color='DarkSlateGrey')
            ),
            name=servico,
            text=texto,
            hoverinfo='text+x'
        ))
    
    fig.update_layout(
        title='Histórico de Status dos Serviços',
        xaxis_title='Data/Hora',
        yaxis_title='Serviço',
        showlegend=False,
        height=600,
        hovermode='closest'
    )
    
    return pyo.plot(fig, include_plotlyjs=False, output_type='div', config={'responsive': True})

@app.route('/grafico_consumo.html')
def exibir_grafico_html():
    caminho = os.path.dirname(__file__)
    return send_from_directory(caminho, "grafico_consumo.html")

def gerar_grafico_html_consumo(top_n=7):
    try:
        with open(HISTORICO_ARQUIVO, 'r', encoding='utf-8') as f:
            historico = json.load(f)
        df = pd.DataFrame(historico)
        df['data'] = pd.to_datetime(df['data'])
        ultimos = df.sort_values('data').groupby('nome_servico').tail(top_n)
        pivot = ultimos.pivot(index='data', columns='nome_servico', values='memoria_mb')
        traces = [go.Scatter(x=pivot.index, y=pivot[col], mode='lines+markers', name=col) for col in pivot.columns]
        layout = go.Layout(title='Consumo de Memória dos Serviços', xaxis_title='Data', yaxis_title='MB')
        fig = go.Figure(data=traces, layout=layout)
        grafico_html = pyo.plot(fig, include_plotlyjs=True, output_type='div')
        with open('grafico_consumo.html', 'w', encoding='utf-8') as f:
            f.write(grafico_html)
        logging.info("Gráfico de consumo gerado com sucesso.")
    except Exception as e:
        logging.error(f"Erro ao gerar gráfico: {e}")

@app.route('/gerar_grafico', methods=['POST'], endpoint='gerar_grafico_manual')
def gerar_grafico_manual():
    try:
        top_n = int(request.form.get("top_n", 7))
        gerar_grafico_html_consumo(top_n=top_n)
        return redirect('/grafico_consumo.html')
    except Exception as e:
        logging.error(f"Erro ao gerar gráfico manualmente: {e}")
        return jsonify({'success': False, 'message': 'Erro ao gerar o gráfico'})

@app.route('/')
def index():
    usuario_rede = os.getenv("USERNAME") or os.getlogin()
    nome_completo = autenticar_ad(usuario_rede, '') or usuario_rede

    mem = psutil.virtual_memory()
    memoria_total = mem.total / (1024 ** 2)
    memoria_usada = (mem.total - mem.available) / (1024 ** 2)
    memoria_livre = memoria_total - memoria_usada

    labels = ['Usada (GB)', 'Livre (GB)']
    values = [memoria_usada / 1024, memoria_livre / 1024]
    colors = ['#FF4136', '#2ECC40']

    fig = go.Figure(data=[go.Pie(labels=labels, values=values, marker=dict(colors=colors))])
    fig.update_layout(title_text='Consumo de Memória do Servidor')
    grafico = pyo.plot(fig, include_plotlyjs=False, output_type='div', config={'responsive': True})

    servicos = listar_servicos_totvs()
    servicos = listar_servicos_totvs()
    servicos.sort(key=lambda x: x['nome_exibicao'].lower())  # ordena por nome de exibição

    servicos_para_template = [ {
        'nome_servico': svc['nome_servico'],
        'nome_exibicao': svc['nome_exibicao'],
        'status': svc['status'],
        'inicio': svc['inicio'],
        'pid': svc['pid'],
        'exe': svc['exe'],
        'memoria_mb': svc['memoria_mb'],
        'historico': svc.get('historico', [])
    } for svc in servicos ]

    total_servicos = len(servicos)
    total_rodando = sum(1 for svc in servicos if svc['status'] == 'Rodando')
    total_parado = sum(1 for svc in servicos if svc['status'] == 'Parado')

    grafico_status = gerar_grafico_status()

    return render_template(
        'index.html',
        grafico=grafico,
        grafico_status=grafico_status,
        servicos_totvs=servicos_para_template,
        REINICIAR_AUTOMATICO=REINICIAR_AUTOMATICO,
        nome_completo=nome_completo,
        total_servicos=total_servicos,
        total_rodando=total_rodando,
        total_parado=total_parado
    )

@app.route('/iniciar/<service_name>', methods=['POST'])
def iniciar(service_name):
    if iniciar_servico(service_name):
        return jsonify({'success': True, 'message': f'Serviço {service_name} iniciado com sucesso'})
    return jsonify({'success': False, 'message': f'Falha ao iniciar serviço {service_name}'})

@app.route('/parar/<service_name>', methods=['POST'])
def parar(service_name):
    if parar_servico(service_name):
        return jsonify({'success': True, 'message': f'Serviço {service_name} parado com sucesso'})
    return jsonify({'success': False, 'message': f'Falha ao parar serviço {service_name}'})

@app.route('/reiniciar/<service_name>', methods=['POST'])
def reiniciar(service_name):
    if reiniciar_servico(service_name):
        return jsonify({'success': True, 'message': f'Serviço {service_name} reiniciado com sucesso'})
    return jsonify({'success': False, 'message': f'Falha ao reiniciar serviço {service_name}'})

# === NOVA Função: Executa a geração apenas se for segunda-feira às 08h ===
def agendador_geracao_html_semanal():
    """Verifica a cada hora se é segunda-feira às 08h para gerar o gráfico HTML."""
    ultima_data_executada = None
    while True:
        agora = datetime.now()
        if agora.weekday() == 0 and agora.hour == 8:
            data_hoje = agora.date()
            if ultima_data_executada != data_hoje:
                logging.info("Executando geração semanal de gráfico HTML.")
                try:
                    gerar_grafico_html_consumo()
                    ultima_data_executada = data_hoje
                except Exception as e:
                    logging.error(f"Erro ao gerar gráfico HTML semanal: {e}")
        time.sleep(3600)  # Espera 1 hora

# Agendador de reinício fixo baseado em config.json
def agendador_reinicio_servico_horario_fixo():
    ultima_execucao = None
    while True:
        config = carregar_configuracao()
        agendado = config.get("agendado", {})
        service_name = agendado.get("servico")
        hora = agendado.get("hora", 3)
        minuto = agendado.get("minuto", 0)

        if not service_name:
            time.sleep(60)
            continue

        agora = datetime.now()
        if agora.hour == hora and agora.minute == minuto:
            if ultima_execucao != agora.date():
                logging.info(f"[Agendado] Reiniciando serviço {service_name} às {hora:02d}:{minuto:02d}")
                reiniciar_servico(service_name)

                try:
                    enviar_mensagem_telegram(
                        TELEGRAM_TOKEN,
                        TELEGRAM_CHAT_ID,
                        f"⏰ Reinício agendado do serviço <b>{service_name}</b> realizado com sucesso em {agora.strftime('%H:%M')}"
                    )
                except Exception as e:
                    logging.error(f"Erro ao enviar Telegram após reinício agendado: {e}")

                ultima_execucao = agora.date()

        time.sleep(60)

# Inicia a thread de monitoramento sempre
threading.Thread(target=monitoramento_background, daemon=True).start()
threading.Thread(target=agendador_geracao_html_semanal, daemon=True).start()
threading.Thread(target=agendador_reinicio_servico_horario_fixo, daemon=True).start()

if __name__ == '__main__':
    logging.info("Iniciando servidor Waitress em 10.18.23.11:5100")
    serve(app, host='10.18.23.11', port=5100)
