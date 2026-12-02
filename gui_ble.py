import os
import subprocess
from guizero import App, Text, PushButton

def startBLE():
    subprocess.run(["python", "connectNEW.py"])

app = App(bg="lightblue", width="170", height="200")
text0 = Text(app, text="Bluetooth Manager", align="top", width="fill")
text1 = Text(app, align="top", width="fill")
button0 = PushButton(app, text="Click to Connect", command=startBLE, 
					align="top")

app.display()
