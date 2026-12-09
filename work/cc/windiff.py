import subprocess, numpy as np, sys
def frames(path, w=1280, h=720):
    p = subprocess.run(["ffmpeg","-loglevel","error","-i",path,"-f","rawvideo","-pix_fmt","rgb24","-"], capture_output=True)
    a = np.frombuffer(p.stdout, np.uint8)
    return a.reshape(-1, h, w, 3).astype(np.int16)
A = frames(sys.argv[1]); B = frames(sys.argv[2])
n = min(len(A), len(B))
x0,x1,y0,y1 = 378,1249,95,630
res=[]
for i in range(n):
    d = np.abs(A[i,y0:y1,x0:x1]-B[i,y0:y1,x0:x1]).max(2)
    res.append((d.mean(), (d>40).mean()*100))
res=np.array(res)
print("frames",n,"mean absdiff avg %.2f max %.2f; %% px >40: avg %.2f max %.2f" % (res[:,0].mean(), res[:,0].max(), res[:,1].mean(), res[:,1].max()))
worst = res[:,1].argmax(); print("worst frame", worst)
# outside window: wallpaper/jolly change
for off in (-2,-1,0,1,2):
    m=[]
    for i in range(10, n-10, 10):
        d=np.abs(A[i,y0:y1,x0:x1]-B[i+off,y0:y1,x0:x1]).max(2); m.append((d>40).mean()*100)
    print("offset",off,"%.3f"%np.mean(m))
