# Noronha Markdown

Aplicativo para Windows e macOS (Apple Silicon), em Python, que converte documentos do Office, PDFs (inclusive escaneados), e-mails, páginas e imagens em Markdown limpo, pronto para colar ou anexar em ferramentas de IA. Funciona por janela ou linha de comando; no Windows, também pelo botão direito do Explorer e por atalho global.

(Antes se chamava "Conversor Markdown" e depois "MD Noronha"; os executáveis eram `MarkdownConverter.exe` e `MDNoronha.exe`.)

## Formatos suportados

- Word: `.docx`; também `.doc`, `.rtf` e `.odt` (precisa do LibreOffice instalado)
- PowerPoint: `.pptx` · Livros: `.epub` (via [MarkItDown](https://github.com/microsoft/markitdown))
- E-mails: `.eml` e Outlook `.msg`
- Excel e planilhas: `.xlsx`, `.xlsm`, `.xltx`, `.xltm`, `.xls`, `.csv`, `.tsv`
- PDF: `.pdf`
- HTML e páginas salvas: `.html`, `.htm`, `.xhtml`, `.mhtml`, `.mht`
- Imagens: `.png`, `.jpg`, `.jpeg`, `.webp`, `.tif`, `.tiff`, `.bmp`, `.gif`
- Assinados: `.p7s` (CMS em DER, BER ou base64): converte o documento de dentro. **A assinatura não é verificada.**
- Compactados: `.zip` e `.rar` (o `.rar` precisa do 7-Zip ou do UnRAR)
- Áudio e vídeo: `.m4a`, `.mp3`, `.ogg`, `.opus`, `.wav`, `.mp4` (degravação opcional)

## Assinados, compactados, cópias, arquivos grandes e áudio

- **Compactados:** o conteúdo vira um só `.md`, com a lista do que entrou e do que ficou de fora. Há proteção contra caminhos maliciosos, arquivo armadilha (até 2.000 arquivos, 2 GB e taxa de compressão de 200 vezes) e aninhamento (até 3 níveis de `.zip`/`.rar`/`.p7s`).
- **Cópias idênticas** (SHA-256, mesma extensão) no mesmo lote são convertidas uma vez e listadas.
- **Arquivo muito grande:** acima de `limite_tokens_md` (padrão 150.000; `0` desliga), o `.md` vira um índice e o texto inteiro vai para a pasta `nome - partes`. "Copiar Markdown" copia o índice.
- **Degravação:** usa `ferr degravar` se o `ferr` estiver no PATH; senão, o `faster-whisper`, se instalado (`pip install faster-whisper`; não vai no EXE). Para outro programa, informe `degravar_cmd`: ele recebe `ARQUIVO -o PASTA` (ou use `{arquivo}` e `{pasta}`) e deve gravar um `.txt` na pasta. Use caminhos absolutos para scripts. O resultado é automático: confira com o áudio.

## Instalação

Na pasta do projeto:

```powershell
python -m pip install -r requirements.txt
```

Para OCR, instale também o Tesseract OCR para Windows (o `instalar_tesseract_ocr.bat` faz isso, junto com o OCRmyPDF e os idiomas). Se o comando `tesseract` não ficar disponível automaticamente, preencha `tesseract_cmd` no `config.json`, por exemplo:

```json
"tesseract_cmd": "C:\\Program Files\\Tesseract-OCR\\tesseract.exe"
```

## A janela

```powershell
python app.py
```

1. **Adicione** arquivos ou pastas inteiras: arraste para a lista, use os botões ou cole com Ctrl+V arquivos copiados no Explorer. Formatos não suportados são recusados na hora.
2. Clique em **Converter**. Cada linha mostra a situação (Na fila, Convertendo, Pronto, Erro) e o tamanho aproximado em tokens. Há barra de andamento, tempo decorrido e botão **Cancelar**, que interrompe também um OCR em curso.
3. Use **Copiar Markdown** para levar o texto direto à área de transferência (dos itens selecionados ou da lista toda) ou **Mostrar na pasta** para abrir o Explorer com o arquivo selecionado.

Na lista: duplo clique abre o Markdown (ou mostra a mensagem de erro), Delete remove, Alt+↑/↓ muda a ordem e o botão direito traz as demais ações, entre elas "Converter de novo". Arquivos já convertidos não são reconvertidos ao clicar em Converter outra vez.

Opções da janela:

| Opção | O que faz |
|---|---|
| Salvar ao lado do arquivo original / nesta pasta | Define o destino. Fica salvo e vale também para o atalho e o botão direito. |
| Forçar OCR nos PDFs | Refaz o OCR de todas as páginas dos PDFs, mesmo as que já têm texto. Os demais arquivos seguem no modo automático. |
| Juntar tudo em um único .md | Gera um só arquivo, com índice, na ordem da lista. |
| Abrir ao terminar | Abre o Markdown (ou a pasta, se forem vários). |
| Substituir o .md que já existir | Desligado, cria `arquivo (1).md`, `arquivo (2).md`… |
| Tirar cabeçalho e rodapé repetidos (PDF) | Veja "Limpeza para IA". |
| Mascarar CPF, CNPJ, e-mail e telefone | Desligado por padrão. Veja "Mascarar dados". |

O botão **Tema claro / Tema escuro** troca a aparência; no primeiro uso ela segue o Windows.

## Limpeza para IA

- **Cabeçalho YAML** no início de cada Markdown: arquivo de origem, data, método, se houve OCR, páginas, número do processo (padrão CNJ, quando aparece no texto) e tamanho aproximado em tokens. Desligue com `"front_matter": false`.
- **Marcador de página compacto:** `[p. 12]` no lugar de `## Página 12`. Desligue com `"compact_page_marks": false`.
- **Cabeçalho e rodapé repetidos de PDF:** em PDFs com 4 páginas ou mais, as linhas que se repetem em pelo menos 60% das páginas, entre as 3 primeiras ou 3 últimas de cada uma (nome do tribunal, carimbo de assinatura eletrônica, paginação), são removidas **a partir da segunda ocorrência**; a primeira fica, então nada de informação se perde. Paginação pura ("Num. 123 - Pág. 4", "Página 3 de 20") sai sempre. O que foi removido fica registrado em `logs/app.log`. Desligue na janela ou com `"clean_headers_footers": false`.
- **Estimativa de tokens:** cerca de 3,5 caracteres por token. É aproximação para saber a ordem de grandeza, não a contagem exata de nenhum modelo.

### Mascarar dados (opcional)

Com a opção ligada, o programa troca por `[CPF]`, `[CNPJ]`, `[E-MAIL]` e `[TELEFONE]` os dados escritos com a pontuação usual, e troca os nomes que você listar no `config.json`:

```json
"mask_data": true,
"mask_names": { "Fulano de Tal": "AUTOR", "Empresa Exemplo Ltda": "RÉ" }
```

Limites: o programa **não** descobre nomes sozinho e não mascara RG, endereço, conta bancária nem CPF/CNPJ sem pontos. Leia o resultado antes de enviar: a opção reduz a exposição, não garante o sigilo.

## Linha de comando

```powershell
python app.py "C:\caminho\arquivo.pdf"
python app.py "C:\caminho\arquivo.pdf" --mode pdf_ocr
python app.py a.pdf b.docx --sem-aviso
```

O `.md` é salvo na pasta do arquivo original (ou em `output_dir`). O início, o sucesso e os erros aparecem como notificação do Windows; use `--sem-aviso` em scripts.

## Segundo plano, atalho e bandeja

```powershell
python app.py --background
```

Selecione um ou mais arquivos no Windows Explorer e aperte o atalho (padrão `Ctrl+Alt+M`). O programa avisa quando começa e quando termina. Se o foco não estiver no Explorer, abre uma janela para escolher os arquivos. O ícone na bandeja tem `Abrir janela`, `Converter seleção do Explorer`, `Mostrar o último Markdown na pasta` e `Sair`.

## config.json

```json
{
  "hotkey": "ctrl+alt+m",
  "output_mode": "same_folder",
  "output_dir": "",
  "overwrite": false,
  "open_after_conversion": false,
  "ocr_language": "por+eng",
  "tesseract_cmd": "",
  "tessdata_dir": "",
  "min_pdf_text_chars": 40,
  "pdf_render_dpi": 300,
  "deskew": true,
  "use_ocrmypdf": false,
  "pdf_layout": "off",
  "ocr_osd": true,
  "ocr_osd_min_conf": 3.0,
  "ocr_preprocess": true,
  "ocr_legal_fix": true,
  "image_page_coverage": 0.5,
  "ocr_workers": 0,
  "ocr_timeout_min": 180,
  "front_matter": true,
  "compact_page_marks": true,
  "clean_headers_footers": true,
  "mask_data": false,
  "mask_names": {},
  "limite_tokens_md": 150000,
  "degravar_cmd": "",
  "theme": "auto",
  "window_geometry": ""
}
```

`ocr_timeout_min` limita o tempo total de OCR por PDF (0 = sem limite). O padrão de `pdf_layout` é `off`, que usa o motor legado de extração. `auto` e `on` usam o motor de layout quando disponível e verificam o texto para recuperar páginas com divergência. `image_page_coverage` é a fração da página coberta por uma imagem que aciona a triagem de páginas mistas. `ocr_osd` detecta páginas giradas com confiança mínima definida em `ocr_osd_min_conf`. `ocr_preprocess` normaliza fundos com sombras e `ocr_legal_fix` corrige confusões de OCR envolvendo `º`, `ª` e `§`.

`theme` aceita `auto`, `claro` ou `escuro`. Se o arquivo tiver um erro de digitação, o programa avisa na janela e usa os valores padrão, sem sobrescrever o seu arquivo.

## Logs

Os logs ficam em:

```text
logs/app.log
```

## Empacotar em EXE

Execute:

```powershell
.\build_exe.bat
```

O executável será criado em:

```text
dist\NoronhaMarkdown.exe
```

## Menu de contexto do Windows

Para adicionar `Converter com Noronha Markdown` ao clique direito dos arquivos suportados (e tirar a entrada do nome antigo):

```powershell
.\install_context_menu.bat
```

Para remover:

```powershell
.\uninstall_context_menu.bat
```

## Limitações da primeira versão

- OCR depende do Tesseract instalado no computador.
- PDFs em colunas podem ter texto extraído fora da ordem ideal.
- Tabelas complexas de Word podem ser simplificadas.
- Arquivos manuscritos ou imagens de baixa qualidade podem ter OCR impreciso.
- O atalho global pode depender de permissões do Windows e do foco do Explorer.

## Versão 3 (12/12/2026)

- **Nome novo:** Noronha Markdown (`dist\NoronhaMarkdown.exe`). Depois de recompilar, rode `install_context_menu.bat` e `criar_atalho_area_de_trabalho.bat` para atualizar o botão direito e o atalho.
- **Janela nova:** lista com situação e tokens por arquivo, pastas inteiras, andamento com Cancelar, Copiar Markdown, juntar tudo em um só arquivo, tema claro/escuro.
- **Retorno em todo lugar:** botão direito e atalho avisam início, sucesso e erro; o atalho aceita vários arquivos selecionados.
- **Limpeza para IA:** cabeçalho YAML, `[p. N]`, remoção de cabeçalho/rodapé repetido e opção de mascarar dados.
- **OCR:** limite de tempo e cancelamento do OCRmyPDF; o motivo de uma falha dele vai para o log.

## Versão 3.1 (19/12/2026)

- **MacBook:** aplicativo para Apple Silicon, com OCR embutido ([baixar](https://github.com/raphaelmsnoronha/noronha-markdown/releases/latest)).
- **Processos:** divide o PDF do eproc por evento e o do PJe por documento, com índice; peças grandes saem em partes.
- **Busca:** cada conversão alimenta um banco local, e a busca devolve só o trecho, com evento e página.
- **Confiabilidade:** valores e datas que somem da página reprovam a extração; comentários do PDF vão para o texto; correções de perda de texto, sobrescrita e travamentos.
- **Licença:** passa a ser AGPL-3.0, e os testes rodam a cada envio.

## Versão 3.2 (20/12/2026)

- **Arquivos assinados e compactados:** abre `.p7s` (sem verificar a assinatura), `.zip` e `.rar`, este último quando há 7-Zip ou unrar no computador.
- **Áudio e vídeo:** são degravados quando há `ferr` ou `faster-whisper` instalado, e o texto sai marcado como degravação automática a conferir.
- **Cópias e arquivos grandes:** cópias idênticas são convertidas uma vez só, e resultados acima de 150 mil tokens saem em índice e partes.
- **Números do OCR:** CPF, CNPJ e Renavam com dígito inválido, chassi estranho e números lidos com pouca confiança ganham `[conferir]`, sem que o número seja alterado.
- **OCR:** corrige a perda de letras na margem esquerda e ficou mais rápido, embora páginas digitalizadas de lado tenham ficado mais lentas.

## Versão 3.4 (24/12/2026)

- **PDFs grandes mais rápidos:** a partir de 60 páginas de texto, a leitura usa até 6 processos, com o mesmo resultado. Num PDF de 1.063 páginas, num computador de 8 núcleos, a conversão caiu de 37 para 20 minutos.
- **Proteção:** se os processos ficarem 3 minutos sem concluir nenhum bloco, o programa volta à leitura uma página de cada vez.

## Versão 3.3 (24/12/2026)

- **Digitalizações ruins:** página granulada, que antes não gerava texto, agora é filtrada e lida; página torta é endireitada até 10°.
- **PDFs com letras quebradas:** quando o extrator troca letras por símbolos ilegíveis, vale o texto simples da página.
- **Windows:** o botão direito abre a janela já convertendo, com o progresso à vista.
- **Arquivos:** um `.md` de entrada nunca é sobrescrito, nomes que só mudam em maiúsculas ou acentos não se apagam, e a gravação funciona em pendrive exFAT e pasta de rede.
- **Formatos:** texto em UTF-16, datas e erros de `.xls` antigos, aviso de Office com senha e de imagem não lida em página digital.
- **macOS:** atalhos, menu, tema, colagem de arquivos do Finder e abertura de documentos pelo Finder.

## MacBook (Apple Silicon)

Baixe o `NoronhaMarkdown-mac.zip` na [página de versões](https://github.com/raphaelmsnoronha/noronha-markdown/releases/latest), descompacte e arraste o `NoronhaMarkdown.app` para Aplicativos.

O app não é notarizado pela Apple. Na primeira abertura, se o macOS bloquear, vá em Ajustes do Sistema → Privacidade e Segurança → **Abrir Mesmo Assim**.

O OCR (Tesseract, português e inglês) vai dentro do app. Para `.doc`, `.rtf` e `.odt`, instale o LibreOffice. O atalho global, o ícone na bandeja e o menu do botão direito existem só no Windows.

## Licença

Copyright (c) 2026 Raphael Noronha

Código sob a [GNU Affero General Public License v3.0 ou posterior](LICENSE) (AGPL-3.0-or-later), sem garantia. Você pode usar, modificar e redistribuir; quem distribuir o programa (inclusive o .exe) ou oferecê-lo pela rede precisa entregar o código-fonte, com as modificações, sob a mesma licença.

A escolha acompanha o [PyMuPDF/pymupdf4llm](https://github.com/pymupdf/PyMuPDF), que é AGPL-3.0 e vai embutido no .exe. Bibliotecas de terceiros mantêm as próprias licenças. Versões publicadas antes desta mudança continuam sob a licença MIT.
