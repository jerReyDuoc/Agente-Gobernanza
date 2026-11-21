FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8501

# Al iniciar: crea la base de datos, construye el índice normativo (requiere GOOGLE_API_KEY)
# y levanta la interfaz.
CMD ["sh", "-c", "python data/seed.py && python -m agent_app.ingest && streamlit run app.py --server.port=8501 --server.address=0.0.0.0"]
