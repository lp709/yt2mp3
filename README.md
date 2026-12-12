# YouTube → MP3

Baixador de vídeos do YouTube que extrai o áudio em MP3, com metadados
(título/artista) e capa do vídeo embutidos.

## Como usar

```bash
./run.sh
```

Na primeira execução ele cria o ambiente virtual (`.venv`) e instala as
dependências. Depois abra:

**http://127.0.0.1:5000**

Cole o link do vídeo, escolha a qualidade (96–320 kbps) e clique em
**Baixar MP3**. O arquivo é salvo direto na pasta de downloads do navegador.

### Sem o script

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py
```

## Detalhes

- Usa [yt-dlp](https://github.com/yt-dlp/yt-dlp) para baixar e o FFmpeg
  embutido via `imageio-ffmpeg` (não precisa instalar FFmpeg no sistema).
- Aceita links de vídeo, Shorts, `youtu.be`, YouTube Music e playlists.
  Links de canais/perfis são recusados de propósito.
- Links de **mix/rádio** (`&list=RD...`) baixam só o vídeo, não a playlist
  gerada automaticamente.
- **Vídeo único:** entrega um `.mp3` direto.
- **Playlist:** baixa cada vídeo e entrega tudo em um `.zip` (até 200 vídeos,
  numerados na ordem da playlist). Playlists maiores baixam apenas os 200
  primeiros, com aviso na tela. A interface mostra o progresso item a item.
- Metadados (título/artista) e capa do vídeo são embutidos nos MP3.
- O arquivo pronto fica disponível para rebaixar por 1 hora; depois os
  temporários são apagados automaticamente.
- Até 2 downloads simultâneos.
- Configuração por variáveis de ambiente:
  - `PORT=8080 ./run.sh` — porta do servidor.
  - `MAX_PLAYLIST=300 ./run.sh` — muda o limite de vídeos por playlist.

## Aviso

Baixe apenas conteúdo que você tem o direito de usar. Respeite os termos do
YouTube e os direitos autorais dos criadores.
