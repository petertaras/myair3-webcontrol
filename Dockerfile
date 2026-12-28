FROM python:3.14-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 MYAIR3_DATA_DIR=/data
RUN install -d -m 0700 -o 10001 -g 10001 /data

COPY myair3_web.py index.html ./
COPY static/ ./static/
RUN chmod a+r myair3_web.py index.html && chmod -R a+rX static

USER 10001:10001
EXPOSE 8088
CMD ["python", "myair3_web.py"]
