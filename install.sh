#!/bin/bash
set -e

INSTALL_DIR="$HOME/rag-platform"

echo "============================================"
echo "  RAG Platform 설치"
echo "============================================"
echo
echo "  설치 경로: $INSTALL_DIR"
echo

# 1. Check Python
if ! command -v python3 &> /dev/null; then
    echo "[오류] Python3이 설치되어 있지 않습니다."
    echo "  macOS: brew install python"
    echo "  Linux: sudo apt install python3 python3-venv"
    exit 1
fi

# 2. Copy project files
echo "[1/5] 파일 복사 중..."
mkdir -p "$INSTALL_DIR"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
for d in src web scripts config; do
    if [ -d "$SCRIPT_DIR/$d" ]; then
        cp -r "$SCRIPT_DIR/$d" "$INSTALL_DIR/"
    fi
done

for f in requirements.txt run_web.py .gitignore .ragignore CLAUDE.md README.md .env .gitattributes; do
    if [ -f "$SCRIPT_DIR/$f" ]; then
        cp "$SCRIPT_DIR/$f" "$INSTALL_DIR/"
    fi
done

echo "  → $INSTALL_DIR"
cd "$INSTALL_DIR"

# 3. Create venv
if [ ! -d ".venv" ]; then
    echo "[2/5] 가상환경 생성 중..."
    python3 -m venv .venv
else
    echo "[2/5] 가상환경이 이미 존재합니다. 건너뜁니다."
fi

# 4. Detect GPU and install PyTorch
echo "[3/5] GPU 감지 중..."

GPU_TYPE="cpu"

if [[ "$(uname)" == "Darwin" ]]; then
    if sysctl -n machdep.cpu.brand_string 2>/dev/null | grep -qi "Apple"; then
        GPU_TYPE="mps"
        echo "  Apple Silicon 감지 (MPS 가속 사용)"
    fi
elif command -v nvidia-smi &> /dev/null; then
    GPU_TYPE="cuda"
    echo "  NVIDIA GPU 감지:"
    nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits 2>/dev/null
elif command -v rocminfo &> /dev/null; then
    GPU_TYPE="rocm"
    echo "  AMD ROCm GPU 감지"
fi

echo
if [ "$GPU_TYPE" == "cuda" ]; then
    echo "  PyTorch + CUDA 설치 중 (시간이 걸릴 수 있습니다)..."
    .venv/bin/pip install torch --extra-index-url https://download.pytorch.org/whl/cu128
elif [ "$GPU_TYPE" == "rocm" ]; then
    echo "  PyTorch + ROCm 설치 중..."
    .venv/bin/pip install torch --extra-index-url https://download.pytorch.org/whl/rocm6.2
elif [ "$GPU_TYPE" == "mps" ]; then
    echo "  PyTorch 설치 중 (MPS 가속 자동 활성화)..."
    .venv/bin/pip install torch
else
    echo "  [경고] GPU를 감지하지 못했습니다. CPU 모드로 설치합니다."
    echo "  임베딩 속도가 매우 느릴 수 있습니다."
    echo
    .venv/bin/pip install torch
fi

# 5. Install other dependencies
echo "[4/5] 의존성 설치 중..."
.venv/bin/pip install -r requirements.txt

# 6. Create launcher / desktop entry
echo "[5/5] 런처 생성 중..."

cat > "$INSTALL_DIR/_start.sh" << 'LAUNCHER'
#!/bin/bash
cd "$(dirname "$0")"
echo "RAG Platform 시작 중..."
.venv/bin/python run_web.py &
SERVER_PID=$!
for i in $(seq 1 60); do
    if curl -s -o /dev/null -w "%{http_code}" http://localhost:7860/api/setup/status 2>/dev/null | grep -q "200"; then
        if [[ "$(uname)" == "Darwin" ]]; then
            open http://localhost:7860
        else
            xdg-open http://localhost:7860 2>/dev/null || echo "브라우저를 열어주세요: http://localhost:7860"
        fi
        echo "서버 시작 완료! (PID: $SERVER_PID)"
        exit 0
    fi
    sleep 1
done
echo "[오류] 서버 시작 시간 초과"
kill $SERVER_PID 2>/dev/null
exit 1
LAUNCHER
chmod +x "$INSTALL_DIR/_start.sh"

# macOS: create alias in Applications or desktop
if [[ "$(uname)" == "Darwin" ]]; then
    ln -sf "$INSTALL_DIR/_start.sh" "$HOME/Desktop/RAG Platform"
    echo "  바탕화면에 'RAG Platform' 바로가기 생성 완료"
else
    # Linux: create .desktop file
    cat > "$HOME/Desktop/RAG-Platform.desktop" << DESKTOP
[Desktop Entry]
Type=Application
Name=RAG Platform
Exec=$INSTALL_DIR/_start.sh
Path=$INSTALL_DIR
Terminal=true
Comment=RAG Platform 서버 시작
DESKTOP
    chmod +x "$HOME/Desktop/RAG-Platform.desktop"
    echo "  바탕화면에 'RAG Platform' 바로가기 생성 완료"
fi

echo
echo "============================================"
echo "  설치 완료!"
echo
echo "  설치 경로: $INSTALL_DIR"
echo
echo "  서버 시작: 바탕화면 'RAG Platform' 실행"
echo "  서버 종료: 웹 관리 패널 (⚙) → 서버 종료"
echo "============================================"
echo

read -p "지금 서버를 시작하시겠습니까? (Y/n): " START_NOW
if [[ "$START_NOW" =~ ^[Nn]$ ]]; then
    echo "나중에 바탕화면 바로가기로 시작하세요."
    exit 0
fi

exec "$INSTALL_DIR/_start.sh"
