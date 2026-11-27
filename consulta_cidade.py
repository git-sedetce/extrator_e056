import requests
import csv
import os

def processar_ceps(arquivo_entrada, arquivo_saida):
    # Verifica se o arquivo de entrada existe
    if not os.path.exists(arquivo_entrada):
        print(f"Erro: O arquivo '{arquivo_entrada}' não foi encontrado.")
        return

    # Lê os CEPs do arquivo
    with open(arquivo_entrada, 'r', encoding='utf-8') as f:
        ceps = [linha.strip() for linha in f.readlines() if linha.strip()]

    resultados = []

    print(f"Processando {len(ceps)} CEPs...")

    for cep in ceps:
        cep_limpo = "".join(filter(str.isdigit, cep))
        
        if len(cep_limpo) != 8:
            resultados.append({"CEP": cep, "Cidade": "Formato inválido"})
            continue
            
        try:
            url = f"https://viacep.com.br/ws/{cep_limpo}/json/"
            response = requests.get(url, timeout=5)
            data = response.json()
            
            if "erro" in data:
                resultados.append({"CEP": cep, "Cidade": "CEP não encontrado"})
            else:
                resultados.append({"CEP": cep, "Cidade": data.get("localidade", "N/A")})
        
        except requests.exceptions.RequestException:
            resultados.append({"CEP": cep, "Cidade": "Erro de conexão"})

    # Salva os resultados em CSV
    with open(arquivo_saida, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=["CEP", "Cidade"])
        writer.writeheader()
        writer.writerows(resultados)
    
    print(f"Concluído! Resultados salvos em: {arquivo_saida}")

# Execução
if __name__ == "__main__":
    caminho_entrada = os.path.join("data", "lista_ceps.txt")
    caminho_saida = "resultado_cidades.csv"
    
    processar_ceps(caminho_entrada, caminho_saida)