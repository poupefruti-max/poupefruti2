# API PoupeFruti

API Flask de leitura de ofertas. A API usa o schema `public` existente e não cria nem altera tabelas.

## Instalar e configurar (PowerShell)

Na raiz do projeto:

```powershell
cd api
py -m venv .venv
.\.venv\Scripts\Activate.ps1
py -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Edite `api/.env` e substitua `DATABASE_URL` pela URL de conexão do Neon. Configure também `SECRET_KEY` com um valor aleatório forte; você pode gerar um com:

```powershell
py -c "import secrets; print(secrets.token_urlsafe(48))"
```

Mantenha o parâmetro `sslmode=require` e não compartilhe `api/.env`.

## Rodar

Com o ambiente virtual ativo, dentro de `api/`:

```powershell
py app.py
```

A API fica em `http://127.0.0.1:5000`. O CORS permite páginas locais servidas em `localhost` ou `127.0.0.1` nas portas 5500, 5173 e 3000, além de páginas abertas por `file://`.

## Dados de demonstração (opcional)

O seed só insere os exemplos quando **as duas tabelas**, `markets` e `offers`, estão vazias. As retiradas são definidas para hoje, das 10h às 19h no horário de São Paulo.

```powershell
py seed.py
```

## Endpoints

```powershell
# Saúde da API
Invoke-RestMethod http://127.0.0.1:5000/health

# Ofertas ativas com unidades disponíveis
Invoke-RestMethod http://127.0.0.1:5000/api/offers

# Filtrar por categoria: fruits, vegetables ou mixed
Invoke-RestMethod 'http://127.0.0.1:5000/api/offers?category=fruits'

# Detalhe de uma oferta (troque 1 pelo id desejado)
Invoke-RestMethod http://127.0.0.1:5000/api/offers/1
```

As colunas `numeric` são serializadas como strings JSON, por exemplo `"price":"14.90"`, para preservar a precisão decimal. A listagem retorna somente ofertas `active` com `quantity_available > 0`; o detalhe retorna a oferta existente pelo id.

## Cadastro e login de compradores

```powershell
$cadastro = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:5000/api/auth/register -ContentType 'application/json' -Body '{"email":"comprador@example.com","password":"senha-segura-123"}'
$cadastro.token

$login = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:5000/api/auth/login -ContentType 'application/json' -Body '{"email":"comprador@example.com","password":"senha-segura-123"}'
Invoke-RestMethod -Uri http://127.0.0.1:5000/api/auth/me -Headers @{ Authorization = "Bearer $($login.token)" }
```

Cadastro e login retornam um token válido por sete dias. O navegador guarda o token em `localStorage`, valida a sessão ao abrir a home e o botão **Sair** o remove.
