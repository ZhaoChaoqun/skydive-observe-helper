import struct, ipaddress, random
L="10.18.200.22"; R="20.1.2.3"
pk=[]
t=1797577800.0
def udp(src,sp,dst,dp,payload):
    u=struct.pack(">HHHH",sp,dp,8+len(payload),0)+payload
    ip=struct.pack(">BBHHHBBH4s4s",0x45,0,20+len(u),0,0,64,17,0,ipaddress.ip_address(src).packed,ipaddress.ip_address(dst).packed)
    return b"\x00"*12+b"\x08\x00"+ip+u
def tcp(src,sp,dst,dp,payload):
    tc=struct.pack(">HHIIBBHHH",sp,dp,0,0,0x50,0x18,65535,0,0)+payload
    ip=struct.pack(">BBHHHBBH4s4s",0x45,0,20+len(tc),0,0,64,6,0,ipaddress.ip_address(src).packed,ipaddress.ip_address(dst).packed)
    return b"\x00"*12+b"\x08\x00"+ip+tc
def add(dt,frame):
    global t; t+=dt; pk.append((t,frame))
cookie=b"\x21\x12\xa4\x42"
user=b"abcd:efgh"; attr=struct.pack(">HH",6,len(user))+user+b"\x00"*((4-len(user)%4)%4)+struct.pack(">HH",0x25,0)
add(0.0,udp(L,56304,R,3478,struct.pack(">HH",1,len(attr))+cookie+b"T"*12+attr))
xp=56304^0x2112; xip=bytes(a^b for a,b in zip(ipaddress.ip_address("203.0.113.9").packed,cookie))
xa=struct.pack(">HHBBH",0x20,8,0,1,xp)+xip
add(0.04,udp(R,3478,L,56304,struct.pack(">HH",0x101,len(xa))+cookie+b"T"*12+xa))
def dtls(ct,epoch,hs=None,n=100):
    body=bytes([hs])+b"\x00"*(n-1) if hs is not None else b"\x00"*n
    return bytes([ct])+b"\xfe\xfd"+struct.pack(">H",epoch)+b"\x00"*6+struct.pack(">H",len(body))+body
add(0.01,udp(L,56304,R,3478,dtls(22,0,1)))
add(0.05,udp(R,3478,L,56304,dtls(22,0,2)))
add(0.01,udp(L,56304,R,3478,dtls(20,0)))
for i in range(100):
    add(0.02,udp(L,56304,R,3478,bytes([0x80,111])+struct.pack(">HII",i,i*960,0x1111)+b"a"*80))
    if i%3==0:
        add(0.001,udp(L,56304,R,3478,bytes([0x80,96|(0x80 if i%6==0 else 0)])+struct.pack(">HII",i,i*3000,0x2222)+b"v"*900))
    if i%20==0:
        add(0.001,udp(R,3478,L,56304,dtls(23,1,n=300)))
        add(0.001,udp(L,56304,R,3478,dtls(23,1,n=120)))
        add(0.001,udp(R,3478,L,56304,bytes([0x81,205])+b"\x00"*20))
sni=b"chatgpt.com"
ext=struct.pack(">HHHBH",0,len(sni)+5,len(sni)+3,0,len(sni))+sni
hello=b"\x03\x03"+b"r"*32+b"\x00"+struct.pack(">H",2)+b"\x13\x01"+b"\x01\x00"+struct.pack(">H",len(ext))+ext
hs=b"\x01"+struct.pack(">I",len(hello))[1:]+hello
add(0.01,tcp("10.10.10.10",61933,"6.6.0.88",443,b"\x16\x03\x01"+struct.pack(">H",len(hs))+hs))
import os, sys
out_path = sys.argv[1] if len(sys.argv) > 1 else "/tmp/skydive-synthetic.pcap"
os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
with open(out_path, "wb") as f:
    f.write(struct.pack("<IHHiIII",0xa1b2c3d4,2,4,0,0,65535,1))
    for ts,fr in pk:
        f.write(struct.pack("<IIII",int(ts),int((ts%1)*1e6),len(fr),len(fr))+fr)
print(len(pk), "packets ->", out_path)

