@echo off
setlocal
chcp 65001 >nul
set "APP_DIR=%~dp0"
set "EXE=%APP_DIR%dist\NoronhaMarkdown.exe"

if not exist "%EXE%" (
  echo Não encontrei o executável: %EXE%
  echo Rode o build_exe.bat primeiro.
  exit /b 1
)

for %%E in (.docx .doc .rtf .odt .pptx .epub .msg .eml .pdf .xlsx .xlsm .xltx .xltm .xls .csv .tsv .html .htm .xhtml .mhtml .mht .png .jpg .jpeg .webp .tif .tiff .bmp .gif .p7s .zip .rar .m4a .mp3 .ogg .opus .wav .mp4) do (
  rem Remove a entrada do nome antigo (Conversor Markdown) para não ficarem duas no menu.
  reg delete "HKCU\Software\Classes\SystemFileAssociations\%%E\shell\MarkdownConverter" /f >nul 2>nul
  reg delete "HKCU\Software\Classes\SystemFileAssociations\%%E\shell\MDNoronha" /f >nul 2>nul
  reg add "HKCU\Software\Classes\SystemFileAssociations\%%E\shell\NoronhaMarkdown" /ve /d "Converter com Noronha Markdown" /f >nul
  reg add "HKCU\Software\Classes\SystemFileAssociations\%%E\shell\NoronhaMarkdown" /v "Icon" /d "%EXE%" /f >nul
  reg add "HKCU\Software\Classes\SystemFileAssociations\%%E\shell\NoronhaMarkdown\command" /ve /d "\"%EXE%\" \"%%1\"" /f >nul
)

echo Menu de contexto instalado: "Converter com Noronha Markdown".
endlocal
