# 测试镜像 = 生产镜像的 base stage + 假 Rove。
# 和生产一样"Rove 装在镜像里"，测试不需要为了放假 Rove 多挂一个目录：测的就是生产的 docker run 参数。
ARG BASE=houston-sandbox-base:test
FROM ${BASE}
COPY fake_rove.py /opt/houston/fake_rove.py
COPY fake_pi.py /opt/houston/fake_pi.py
