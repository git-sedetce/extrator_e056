import argparse
import csv
import json
import logging
import os
import sqlite3
import time

from datetime import datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

import requests
from defusedxml import ElementTree as ET
from dotenv import load_dotenv


# ==========================================================
# CONFIGURAÇÕES
# ==========================================================

BASE_DIR = Path(__file__).resolve().parent

load_dotenv(BASE_DIR / ".env")

ENDPOINT = os.getenv("E056_ENDPOINT")
ACCESS_KEY = os.getenv("E056_ACCESS_KEY_ID")
SECRET_KEY = os.getenv("E056_SECRET_ACCESS_KEY")
VERSAO = os.getenv("E056_VERSION", "2.1")

TIMEOUT = int(os.getenv("E056_TIMEOUT", "60"))
INTERVALO = float(os.getenv("E056_INTERVALO_REQUISICOES", "1"))
MAX_TENTATIVAS = int(os.getenv("E056_MAX_TENTATIVAS", "3"))

DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)

ARQUIVO_CSV = DATA_DIR / "empresas_ce.csv"
ARQUIVO_DB = DATA_DIR / "controle_v2.sqlite3"
ARQUIVO_MUNICIPIOS = DATA_DIR / "municipios_ce.csv"

DATA_INICIAL = os.getenv(
    "E056_DATA_INICIAL",
    "2026-09-21"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

logger = logging.getLogger("E056")

SESSION = requests.Session()

SESSION.headers.update({
    "Content-Type": "text/xml; charset=utf-8",
    "SOAPAction": '""'
})


# ==========================================================
# COLUNAS DO CSV
# ==========================================================

COLUNAS = [
    "CNPJ",
    "CNAES",
    "RAZAO_SOCIAL",
    "NOME_FANTASIA",
    "STATUS",
    "PORTE",
    "MUNICIPIO",
    "REGIAO",
    "NU_DDDTELEFONE",
    "NU_TELEFONE",
    "EMAIL",
    "TIPO_LOGRADOURO",
    "NOME_LOGRADOURO",
    "NUM_LOGRADOURO",
    "BAIRRO",
    "CD_OPCAO_SIMPLES_NACIONAL",
    "DATA_ABERTURA",
    "DATA_ENCERRAMENTO"
]


# ==========================================================
# BANCO DE CONTROLE LOCAL
# ==========================================================

def iniciar_banco():

    conn = sqlite3.connect(ARQUIVO_DB)

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS datas_processadas (
            data TEXT PRIMARY KEY
        );

        CREATE TABLE IF NOT EXISTS fila_nires (
            nire TEXT PRIMARY KEY,
            data_processo TEXT NOT NULL,
            status TEXT DEFAULT 'PENDENTE'
        );

        CREATE TABLE IF NOT EXISTS empresas (
            cnpj TEXT PRIMARY KEY,
            nire TEXT,
            dados TEXT NOT NULL
        );
    """)

    conn.commit()

    return conn


# ==========================================================
# FUNÇÕES AUXILIARES
# ==========================================================

def texto(elemento, caminho):

    if elemento is None:
        return ""

    valor = elemento.findtext(caminho)

    return valor.strip() if valor else ""


def formatar_data(valor):

    if not valor:
        return ""

    try:
        return datetime.strptime(
            valor, "%Y%m%d"
        ).strftime("%Y-%m-%d")

    except ValueError:
        return valor


def remover_namespaces(root):

    for elemento in root.iter():

        if "}" in elemento.tag:
            elemento.tag = elemento.tag.split("}", 1)[1]

    return root


# ==========================================================
# CONSTRUÇÃO DO ENVELOPE SOAP
# ==========================================================

def montar_envelope(operacao, parametros):

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<soapenv:Envelope
    xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"
    xmlns:ws="http://ws.ie.gov.br/">

    <soapenv:Header/>

    <soapenv:Body>
        <ws:{operacao}>
            <wsE056Request>

                <accessKeyId>{escape(ACCESS_KEY)}</accessKeyId>

                <secretAccessKey>{escape(SECRET_KEY)}</secretAccessKey>

                {parametros}

            </wsE056Request>
        </ws:{operacao}>
    </soapenv:Body>

</soapenv:Envelope>
"""


# ==========================================================
# EXECUTAR REQUISIÇÃO SOAP
# ==========================================================

def executar_soap(operacao, parametros):

    xml = montar_envelope(operacao, parametros)

    for tentativa in range(1, MAX_TENTATIVAS + 1):

        try:

            time.sleep(INTERVALO)

            response = SESSION.post(
                ENDPOINT,
                data=xml.encode("utf-8"),
                timeout=TIMEOUT
            )

            response.raise_for_status()

            root = ET.fromstring(response.content)

            root = remover_namespaces(root)

            fault = root.find(".//Fault")

            if fault is not None:
                raise RuntimeError("Servidor retornou SOAP Fault")

            retorno = root.find(
                f"./Body/{operacao}Response/return"
            )

            if retorno is None:
                raise RuntimeError("Resposta SOAP inválida")

            status = texto(retorno, "status")

            if status and status != "OK":
                raise RuntimeError(f"Status SOAP: {status}")

            return retorno

        except Exception as erro:

            logger.warning(
                "Operação %s | Tentativa %s/%s | Erro: %s",
                operacao,
                tentativa,
                MAX_TENTATIVAS,
                type(erro).__name__
            )

            if tentativa == MAX_TENTATIVAS:
                raise

            time.sleep(5 * tentativa)


# ==========================================================
# OPERAÇÃO 1 - RECUPERAR NIRES POR DATA
# ==========================================================

def recuperar_empresas_por_data(data):

    retorno = executar_soap(
        "recuperaEmpresasPorDataProcesso",
        f"<data>{escape(data)}</data>"
    )

    total = int(texto(retorno, "total"))

    nires = []

    for empresa in retorno.findall("empresas"):

        nire = texto(empresa, "nire")

        if nire:
            nires.append(nire)

    if total != len(nires):
        raise RuntimeError(
            "Quantidade recebida diferente do total informado"
        )

    logger.info(
        "Data: %s | Total informado: %s | NIREs recebidos: %s",
        data,
        total,
        len(nires)
    )

    return list(dict.fromkeys(nires))


# ==========================================================
# OPERAÇÃO 2 - RECUPERAR DADOS POR NIRE
# ==========================================================

def recuperar_dados_empresa(nire):

    parametros = f"""
        <nire>{escape(nire)}</nire>
        <versao>{escape(VERSAO)}</versao>
    """

    retorno = executar_soap(
        "recuperaDadosEmpresasE056",
        parametros
    )

    if texto(retorno, "status") != "OK":
        raise RuntimeError("Consulta empresarial sem status OK")

    return retorno.findall(
        "./registrosRedesim/registroRedesim/dadosRedesim"
    )

# ==========================================================
# RECUPERAR CNAES DE UMA EMPRESA
# ==========================================================

def recuperar_cnaes(dados):

    atividades = dados.find("atividadesEconomica")

    if atividades is None:
        return ""

    cnaes = []

    # CNAE principal
    principal = texto(
        atividades,
        "cnaeFiscal/codigo"
    )

    if principal:
        cnaes.append(principal)

    # Percorre os elementos relacionados a CNAE
    for elemento in atividades.iter():

        if "cnae" not in elemento.tag.lower():
            continue

        valores = [elemento.text or ""]

        valores.extend(
            codigo.text or ""
            for codigo in elemento.findall(".//codigo")
        )

        for valor in valores:

            codigo = "".join(
                caractere
                for caractere in valor
                if caractere.isdigit()
            )

            if len(codigo) == 7:

                if codigo not in cnaes:
                    cnaes.append(codigo)

    return ",".join(cnaes)

# ==========================================================
# CARREGAR MUNICÍPIOS AUXILIARES
# ==========================================================

def carregar_municipios():

    municipios = {}

    if not ARQUIVO_MUNICIPIOS.exists():

        logger.warning(
            "Arquivo auxiliar de municípios não encontrado"
        )

        return municipios

    with open(
        ARQUIVO_MUNICIPIOS,
        encoding="utf-8-sig",
        newline=""
    ) as arquivo:

        reader = csv.DictReader(
            arquivo,
            delimiter=";"
        )

        for linha in reader:

            codigo = linha["COD_MUNICIPIO"].strip()

            municipios[codigo] = {
                "municipio": linha["MUNICIPIO"].strip(),
                "regiao": linha["REGIAO"].strip()
            }

    return municipios


MUNICIPIOS = carregar_municipios()

def primeiro_valor(elemento, *caminhos):

    for caminho in caminhos:

        valor = texto(elemento, caminho)

        if valor:
            return valor

    return ""


# ==========================================================
# TRANSFORMAR XML EM DICIONÁRIO
# ==========================================================

def transformar_empresa(dados, nire, data_processo):

    codigo_municipio = texto(
        dados,
        "endereco/codMunicipio"
    )

    municipio_soap = primeiro_valor(
        dados,
        "endereco/nomeMunicipio",
        "endereco/municipio/descricao",
        "endereco/municipio/nome"
    )

    municipio_auxiliar = MUNICIPIOS.get(
        codigo_municipio,
        {}
    )

    municipio = (
        municipio_soap
        or municipio_auxiliar.get("municipio")
        or codigo_municipio
    )

    regiao = municipio_auxiliar.get(
        "regiao",
        ""
    )

    simples_nacional = primeiro_valor(
        dados,
        "opcaoSimplesNacional",
        "opcaoSimples",
        "cdOpcaoSimplesNacional"
    )

    data_encerramento = primeiro_valor(
        dados,
        "dataEncerramentoEmpresa",
        "dataEncerramento",
        "dataBaixa"
    )

    tipo_logradouro = primeiro_valor(
        dados,
        "endereco/tipoLogradouro/descricao",
        "endereco/codTipoLogradouro"
    )

    return {

        "CNPJ": texto(
            dados,
            "cnpj"
        ),

        "CNAES": recuperar_cnaes(dados),

        "RAZAO_SOCIAL": texto(
            dados,
            "nomeEmpresarial"
        ),

        "NOME_FANTASIA": texto(
            dados,
            "nomeFantasia"
        ),

        "STATUS": texto(
            dados,
            "situacaoCadastralOrgaoRegistro/descricao"
        ),

        "PORTE": texto(
            dados,
            "porte"
        ),

        "MUNICIPIO": municipio,

        "REGIAO": regiao,

        "NU_DDDTELEFONE": texto(
            dados,
            "contato/dddTelefone1"
        ),

        "NU_TELEFONE": texto(
            dados,
            "contato/telefone1"
        ),

        "EMAIL": texto(
            dados,
            "contato/correioEletronico"
        ),

        "TIPO_LOGRADOURO": tipo_logradouro,

        "NOME_LOGRADOURO": texto(
            dados,
            "endereco/logradouro"
        ),

        "NUM_LOGRADOURO": texto(
            dados,
            "endereco/numLogradouro"
        ),

        "BAIRRO": texto(
            dados,
            "endereco/bairro"
        ),

        "CD_OPCAO_SIMPLES_NACIONAL": simples_nacional,

        "DATA_ABERTURA": formatar_data(
            texto(dados, "dataAberturaEmpresa")
        ),

        "DATA_ENCERRAMENTO": formatar_data(
            data_encerramento
        )
    }


# ==========================================================
# ETAPA 1 - MONTAR FILA DE NIRES
# ==========================================================

def coletar_nires(conn, inicio, fim):

    data_atual = inicio

    while data_atual <= fim:

        data_iso = data_atual.strftime("%Y-%m-%d")
        data_soap = data_atual.strftime("%d/%m/%Y")

        existe = conn.execute("""
            SELECT 1
            FROM datas_processadas
            WHERE data = ?
        """, (data_iso,)).fetchone()

        if existe and data_atual != inicio and data_atual != fim:

            logger.info(
                "Data %s já consultada",
                data_soap
            )

        else:

            try:

                nires = recuperar_empresas_por_data(
                    data_soap
                )

                with conn:

                    for nire in nires:

                        conn.execute("""
                            INSERT INTO fila_nires (
                                nire,
                                data_processo,
                                status
                            )
                            VALUES (?, ?, 'PENDENTE')

                            ON CONFLICT(nire) DO UPDATE SET
                                data_processo =
                                    excluded.data_processo,
                                status = 'PENDENTE'

                            WHERE excluded.data_processo >
                                    fila_nires.data_processo
                                OR (
                                    excluded.data_processo =
                                    fila_nires.data_processo
                                    
                                    AND fila_nires.status = 'CONCLUIDO'
                                )

                        """, (nire, data_iso))

                    conn.execute("""
                        INSERT OR IGNORE INTO datas_processadas (data)
                        VALUES (?)
                    """, (data_iso,))

            except Exception as erro:

                logger.error(
                    "Falha na data %s: %s",
                    data_soap,
                    type(erro).__name__
                )

        data_atual += timedelta(days=1)


# ==========================================================
# ETAPA 2 - PROCESSAR FILA DE NIRES
# ==========================================================

def processar_nires(conn, limite=None):

    sql = """
        SELECT nire, data_processo
        FROM fila_nires
        WHERE status IN ('PENDENTE', 'ERRO')
        ORDER BY data_processo, nire
    """

    if limite is not None:

        registros = conn.execute(
            sql + " LIMIT ?",
            (limite,)
        ).fetchall()

    else:

        registros = conn.execute(sql).fetchall()

    total = len(registros)

    logger.info(
        "NIREs para processamento: %s",
        total
    )

    for indice, (nire, data_processo) in enumerate(
        registros,
        start=1
    ):

        try:

            logger.info(
                "[%s/%s] Consultando NIRE %s",
                indice,
                total,
                nire
            )

            resultados = recuperar_dados_empresa(nire)

            if not resultados:

                raise RuntimeError(
                    "Nenhuma empresa retornada"
                )

            with conn:

                for dados in resultados:

                    uf = texto(
                        dados,
                        "endereco/uf"
                    ).upper()

                    if not uf:

                        raise RuntimeError(
                            "UF não retornada"
                        )

                    if uf != "CE":
                        continue

                    empresa = transformar_empresa(
                        dados,
                        nire,
                        data_processo
                    )

                    if not empresa["CNPJ"]:

                        raise RuntimeError(
                            "CNPJ não retornado"
                        )

                    conn.execute("""
                        INSERT INTO empresas (
                            cnpj,
                            nire,
                            dados
                        )
                        VALUES (?, ?, ?)

                        ON CONFLICT(cnpj) DO UPDATE SET
                            nire = excluded.nire,
                            dados = excluded.dados

                    """, (
                        empresa["CNPJ"],
                        nire,
                        json.dumps(
                            empresa,
                            ensure_ascii=False
                        )
                    ))

                conn.execute("""
                    UPDATE fila_nires
                    SET status = 'CONCLUIDO'
                    WHERE nire = ?
                """, (nire,))

        except Exception as erro:

            logger.error(
                "Erro no NIRE %s: %s",
                nire,
                type(erro).__name__
            )

            with conn:

                conn.execute("""
                    UPDATE fila_nires
                    SET status = 'ERRO'
                    WHERE nire = ?
                """, (nire,))


# ==========================================================
# ETAPA 3 - GERAR CSV
# ==========================================================

def gerar_csv(conn):

    temporario = ARQUIVO_CSV.with_suffix(".csv.tmp")

    registros = conn.execute("""
        SELECT dados
        FROM empresas
        ORDER BY cnpj
    """)

    total = 0

    with open(
        temporario,
        "w",
        newline="",
        encoding="utf-8-sig"
    ) as arquivo:

        writer = csv.DictWriter(
            arquivo,
            fieldnames=COLUNAS,
            delimiter=";",
            quoting=csv.QUOTE_ALL
        )

        writer.writeheader()

        for (dados,) in registros:

            writer.writerow(
                json.loads(dados)
            )

            total += 1

    os.replace(
        temporario,
        ARQUIVO_CSV
    )

    logger.info(
        "CSV gerado: %s",
        ARQUIVO_CSV
    )

    logger.info(
        "Total de empresas exportadas: %s",
        total
    )

# ==========================================================
# ETAPA 4 - OBTER DATA INICIAL PARA CONSULTA
# ==========================================================

def obter_data_inicial(conn):

    inicio = datetime.strptime(
        DATA_INICIAL,
        "%Y-%m-%d"
    ).date()

    registros = conn.execute("""
        SELECT data
        FROM datas_processadas
        WHERE data >= ?
        ORDER BY data
    """, (inicio.isoformat(),))

    esperada = inicio

    for (valor,) in registros:

        consultada = datetime.strptime(
            valor,
            "%Y-%m-%d"
        ).date()

        if consultada > esperada:

            # Existe uma data não consultada
            return esperada

        if consultada == esperada:

            esperada += timedelta(days=1)

    # Reconsulta o último dia para capturar
    # possíveis processos incluídos posteriormente.
    return max(
        inicio,
        esperada - timedelta(days=1)
    )


# ==========================================================
# RESUMO DA EXECUÇÃO
# ==========================================================

def exibir_resumo(conn):

    registros = conn.execute("""
        SELECT status, COUNT(*)
        FROM fila_nires
        GROUP BY status
    """).fetchall()

    logger.info("========== RESUMO ==========")

    for status, quantidade in registros:

        logger.info("%s: %s", status, quantidade)

    total = conn.execute("""
        SELECT COUNT(*) FROM empresas
    """).fetchone()[0]

    logger.info("Empresas armazenadas: %s", total)


# ==========================================================
# EXECUÇÃO PRINCIPAL
# ==========================================================

def main():

    parser = argparse.ArgumentParser(
        description="Extrator de empresas E056"
    )

    parser.add_argument(
        "--inicio",
        required=False
    )

    parser.add_argument(
        "--fim",
        required=False
    )

    parser.add_argument(
        "--limite",
        type=int
    )

    args = parser.parse_args()

    if not all([
        ENDPOINT,
        ACCESS_KEY,
        SECRET_KEY
    ]):

        parser.error(
            "Configure as credenciais no .env"
        )

    if args.limite is not None and args.limite <= 0:

        parser.error(
            "O limite deve ser maior que zero"
        )

    conn = iniciar_banco()

    codigo_saida = 0

    try:

        if args.inicio:

            inicio = datetime.strptime(
                args.inicio,
                "%Y-%m-%d"
            ).date()

        else:

            inicio = obter_data_inicial(conn)

        if args.fim:

            fim = datetime.strptime(
                args.fim,
                "%Y-%m-%d"
            ).date()

        else:

            fim = datetime.now().date()

        if inicio > fim:

            parser.error(
                "Data inicial maior que data final"
            )

        logger.info(
            "========== EXTRAÇÃO E056 =========="
        )

        logger.info(
            "Data inicial: %s",
            inicio.strftime("%d/%m/%Y")
        )

        logger.info(
            "Data final: %s",
            fim.strftime("%d/%m/%Y")
        )

        logger.info(
            "Quantidade de dias: %s",
            (fim - inicio).days + 1
        )

        coletar_nires(
            conn,
            inicio,
            fim
        )

        processar_nires(
            conn,
            args.limite
        )

        dias = (fim - inicio).days + 1

        datas_ok = conn.execute("""
            SELECT COUNT(*)
            FROM datas_processadas
            WHERE data BETWEEN ? AND ?
        """, (
            inicio.isoformat(),
            fim.isoformat()
        )).fetchone()[0]

        pendentes = conn.execute("""
            SELECT COUNT(*)
            FROM fila_nires
            WHERE status != 'CONCLUIDO'
        """).fetchone()[0]

        if datas_ok != dias or pendentes:

            logger.warning(
                "Extração incompleta: datas faltantes=%s, "
                "NIREs pendentes=%s",
                dias - datas_ok,
                pendentes
            )

            codigo_saida = 1

    except KeyboardInterrupt:

        logger.warning(
            "Execução interrompida pelo usuário"
        )

        codigo_saida = 130

    finally:

        try:

            gerar_csv(conn)

            exibir_resumo(conn)

        finally:

            conn.close()

            SESSION.close()

    return codigo_saida


if __name__ == "__main__":

    raise SystemExit(main())