FROM mcr.microsoft.com/dotnet/runtime:10.0.15-noble@sha256:64a538092439382d055c87c0f49092efb8bca883c736c54ae523da7fd8e02d18 AS ocr-dotnet-runtime
FROM --platform=$BUILDPLATFORM mcr.microsoft.com/dotnet/sdk:10.0-noble@sha256:bef136a371963aaa46ec97882845ef6f54dec15728bb4b128b1c2a400ffbc9b4 AS ocr-helper-build

ARG TARGETARCH
WORKDIR /src
COPY workshop_easyocr_helper/WorkshopEasyOcr.csproj workshop_easyocr_helper/Program.cs ./
RUN case "$TARGETARCH" in \
      amd64) rid=linux-x64 ;; \
      arm64) rid=linux-arm64 ;; \
      *) printf 'Unsupported Workshop OCR architecture %s\n' "$TARGETARCH" >&2; exit 1 ;; \
    esac \
    && dotnet publish WorkshopEasyOcr.csproj -c Release -r "$rid" --self-contained false -p:UseAppHost=false -o /ocr-helper

FROM --platform=$BUILDPLATFORM mcr.microsoft.com/dotnet/sdk:10.0-noble@sha256:bef136a371963aaa46ec97882845ef6f54dec15728bb4b128b1c2a400ffbc9b4 AS media-helper-build

ARG TARGETARCH
WORKDIR /src
COPY audio_tagger ./audio_tagger
COPY desktop_image ./desktop_image
COPY html_parser ./html_parser
COPY image_encoder ./image_encoder
COPY pdf_reader ./pdf_reader
RUN case "$TARGETARCH" in \
      amd64) rid=linux-x64 ;; \
      arm64) rid=linux-arm64 ;; \
      *) printf 'Unsupported helper architecture %s\n' "$TARGETARCH" >&2; exit 1 ;; \
    esac \
    && for helper in audio_tagger desktop_image html_parser image_encoder pdf_reader; do \
      dotnet publish "$helper"/*.csproj -c Release -r "$rid" --self-contained false -p:UseAppHost=false \
        -o "/helpers/$helper" || exit 1; \
    done

FROM python:3.13-slim-bookworm AS ocr-data-build

RUN apt-get update && apt-get install -y --no-install-recommends binutils ca-certificates libarchive-tools \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY workshop_ocr_assets.py workshop_ocr_asset_manifest.json workshop_ocr_cedict_edits.json ./
COPY workshop_ocr_notices ./workshop_ocr_notices
RUN python -B workshop_ocr_assets.py /ocr-data

FROM python:3.13-slim-bookworm AS ocr-native-build

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates cmake curl g++ libarchive-dev libcurl4-openssl-dev libgif-dev libjpeg62-turbo-dev \
    libopenjp2-7-dev libpng-dev libtiff-dev libwebp-dev make pkg-config zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN curl -fsSL https://github.com/DanBloomberg/leptonica/archive/refs/tags/1.86.0.tar.gz -o leptonica.tar.gz \
    && echo 'b4447faf61a8786a9b211d58d4103d85d47fd3a5dd418d5a6bc525d41db54ccc  leptonica.tar.gz' | sha256sum -c - \
    && tar -xzf leptonica.tar.gz \
    && cmake -S leptonica-1.86.0 -B /tmp/leptonica -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=ON \
      -DCMAKE_INSTALL_PREFIX=/opt/noctiflux/workshop-ocr -DCMAKE_INSTALL_LIBDIR=lib \
    && cmake --build /tmp/leptonica --parallel 2 \
    && cmake --install /tmp/leptonica \
    && curl -fsSL https://github.com/tesseract-ocr/tesseract/archive/refs/tags/5.5.0.tar.gz -o tesseract.tar.gz \
    && echo 'f2fb34ca035b6d087a42875a35a7a5c4155fa9979c6132365b1e5a28ebc3fc11  tesseract.tar.gz' | sha256sum -c - \
    && tar -xzf tesseract.tar.gz \
    && cmake -S tesseract-5.5.0 -B /tmp/tesseract -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF \
      -DBUILD_TRAINING_TOOLS=OFF -DENABLE_NATIVE=OFF -DCMAKE_PREFIX_PATH=/opt/noctiflux/workshop-ocr \
      -DCMAKE_INSTALL_PREFIX=/opt/noctiflux/workshop-ocr -DCMAKE_INSTALL_RPATH=/opt/noctiflux/workshop-ocr/lib \
    && cmake --build /tmp/tesseract --parallel 2 \
    && cmake --install /tmp/tesseract

FROM python:3.13-slim-bookworm AS scanner-build

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates cmake curl g++ libavcodec-dev libavformat-dev libavutil-dev libebur128-dev \
    libfmt-dev libinih-dev libswresample-dev libtag1-dev make pkg-config xz-utils \
    && curl -fsSL https://github.com/complexlogic/rsgain/releases/download/v3.6/rsgain-3.6-source.tar.xz -o /tmp/rsgain.tar.xz \
    && echo '26d46f1240a83366e82cbc9121a467fc1dcc977c7adfb4e15c99ead6b3d07ec8  /tmp/rsgain.tar.xz' | sha256sum -c - \
    && tar -xJf /tmp/rsgain.tar.xz -C /tmp \
    && cmake -S /tmp/rsgain-3.6 -B /tmp/rsgain-build -DCMAKE_BUILD_TYPE=Release \
    && cmake --build /tmp/rsgain-build --parallel 2

FROM mwader/static-ffmpeg:7.1@sha256:a8090df5f5608daef387e1b2e93b98aaacb4d92153ad904e7d715c725724fca4 AS vmaf-ffmpeg

FROM python:3.13-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
    bash bzip2 calibre ca-certificates curl cd-paranoia ffmpeg file imagemagick libarchive13 libarchive-tools libcurl4 libebur128-1 libespeak-ng1 libfmt9 libgif7 \
    libicu72 libimage-exiftool-perl libinih1 libjpeg-turbo-progs libjpeg62-turbo libmagic1 libopenjp2-7 libpng16-16 libpq5 libssl3 libtiff6 libudfread0 libwebp7 \
    libwebpdemux2 libwebpmux3 \
    libjxl-tools libstdc++6 libtag1v5 mkvtoolnix nodejs par2 poppler-utils unzip xz-utils zip \
    && rm -rf /var/lib/apt/lists/*
COPY --from=scanner-build /tmp/rsgain-build/rsgain /usr/local/bin/rsgain
COPY --from=scanner-build /tmp/rsgain-3.6/LICENSE /usr/local/share/doc/rsgain/LICENSE
# Debian's ExifTool cannot look up places.
RUN curl -fsSL https://codeload.github.com/exiftool/exiftool/tar.gz/refs/tags/13.66 -o /tmp/exiftool.tar.gz \
    && echo '6441c87a9b169e67fbad46b27b37899da8f0aee9484bdf53d70fcd5fd756aeb8  /tmp/exiftool.tar.gz' | sha256sum -c - \
    && mkdir /opt/exiftool \
    && tar -xzf /tmp/exiftool.tar.gz -C /opt/exiftool --strip-components=1 --wildcards '*/exiftool' '*/lib/*' '*/README' \
    && ln -s /opt/exiftool/exiftool /usr/local/bin/exiftool \
    && rm /tmp/exiftool.tar.gz \
    && exiftool -ver
COPY --from=ocr-dotnet-runtime /usr/share/dotnet /usr/share/dotnet
# Debian's FFmpeg has no libvmaf filter. This one is used only to score video quality.
COPY --from=vmaf-ffmpeg /ffmpeg /opt/ffmpeg-static/bin/ffmpeg
COPY --from=media-helper-build /helpers /opt/noctiflux/helpers
COPY --from=ocr-helper-build /ocr-helper /opt/noctiflux/workshop-ocr/easyocr
COPY --from=ocr-native-build /opt/noctiflux/workshop-ocr/bin/tesseract /usr/local/bin/tesseract
COPY --from=ocr-native-build /opt/noctiflux/workshop-ocr/lib/libleptonica.so* /opt/noctiflux/workshop-ocr/lib/
COPY --from=ocr-native-build /opt/noctiflux/workshop-ocr/share/tessdata/configs /opt/noctiflux/workshop-ocr/data/tessdata/configs
COPY --from=ocr-native-build /opt/noctiflux/workshop-ocr/share/tessdata/tessconfigs /opt/noctiflux/workshop-ocr/data/tessdata/tessconfigs
# Tesseract writes invisible text with this font.
COPY --from=ocr-native-build /src/tesseract-5.5.0/tessdata/pdf.ttf /opt/noctiflux/workshop-ocr/data/tessdata/pdf.ttf
COPY --from=ocr-native-build /src/leptonica-1.86.0/leptonica-license.txt /usr/local/share/doc/leptonica/LICENSE
COPY --from=ocr-native-build /src/tesseract-5.5.0/LICENSE /usr/local/share/doc/tesseract/LICENSE
COPY --from=ocr-data-build /ocr-data /opt/noctiflux/workshop-ocr/data
RUN ln -s /usr/share/dotnet/dotnet /usr/local/bin/dotnet \
    && tesseract --version \
    && tesseract --list-langs --tessdata-dir /opt/noctiflux/workshop-ocr/data/tessdata \
    && dotnet --list-runtimes

WORKDIR /app
COPY requirements-oidc.txt requirements-docker-mods.txt requirements-draftboard.txt requirements-library-events.txt requirements-pdf.txt requirements-photos.txt requirements-pictures.txt requirements-sign-in.txt requirements-storage.txt requirements-torrents.txt requirements-voice.txt requirements-workshop-postgres.txt requirements-archive-compat.txt requirements-ldap.txt ./
RUN pip install --no-cache-dir -r requirements-oidc.txt -r requirements-docker-mods.txt -r requirements-draftboard.txt \
    -r requirements-library-events.txt -r requirements-pdf.txt -r requirements-photos.txt -r requirements-pictures.txt -r requirements-sign-in.txt -r requirements-storage.txt -r requirements-torrents.txt -r requirements-voice.txt -r requirements-workshop-postgres.txt -r requirements-archive-compat.txt -r requirements-ldap.txt ffsubsync==0.5.1 \
    && mkdir -p /app/common

COPY *.py *.html *.css *.js *.mjs *.json ./
COPY fonts ./fonts
COPY icons ./icons
COPY languages ./languages
COPY webhook_vendor ./webhook_vendor
COPY player_vendor ./player_vendor
COPY task_parser/published ./task_parser/published
COPY subtitle_language_data ./subtitle_language_data
COPY workshop_language_helper/published ./workshop_language_helper/published
COPY workshop_ocr_helper/published ./workshop_ocr_helper/published
COPY --chmod=755 container_entry.sh /usr/local/bin/noctiflux-entry

ENV NOCTIFLUX_DATA=/data \
    NOCTIFLUX_LISTEN=0.0.0.0 \
    NOCTIFLUX_MOD_STATE=/var/lib/noctiflux-mods \
    DOTNET_RUNNING_IN_CONTAINER=true \
    NOCTIFLUX_AUDIO_TAGGER=/opt/noctiflux/helpers/audio_tagger/AudioTagger.dll \
    NOCTIFLUX_DESKTOP_IMAGE=/opt/noctiflux/helpers/desktop_image/DesktopImage.dll \
    NOCTIFLUX_HTML_PARSER=/opt/noctiflux/helpers/html_parser/HtmlParser.dll \
    NOCTIFLUX_IMAGE_ENCODER=/opt/noctiflux/helpers/image_encoder/ImageEncoder.dll \
    NOCTIFLUX_PDF_READER=/opt/noctiflux/helpers/pdf_reader/PdfReader.dll \
    NOCTIFLUX_WORKSHOP_OCR_BUNDLED_DICTIONARIES=/opt/noctiflux/workshop-ocr/data/dictionaries \
    NOCTIFLUX_WORKSHOP_EASYOCR_HELPER=/opt/noctiflux/workshop-ocr/easyocr/WorkshopEasyOcr.dll \
    TESSDATA_PREFIX=/opt/noctiflux/workshop-ocr/data/tessdata \
    EASYOCRSHARP_CACHE=/data/ocr-models/easyocr \
    PYTHONUNBUFFERED=1
EXPOSE 8787 8788 8790 6881 6881/udp
ENTRYPOINT ["/usr/local/bin/noctiflux-entry"]
CMD ["python", "app.py"]
