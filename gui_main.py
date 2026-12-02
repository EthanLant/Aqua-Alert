import subprocess
from guizero import App, Text, PushButton

def resetFiles():
	with open("alarm.txt", "a") as f:
		f.truncate(0)
	with open("receive.txt", "a") as f:
		f.truncate(0)
	
def monitor():
	alertmessage.repeat(200, monitor)
	with open("alarm.txt") as f2:
		alert = f2.read()
		if (alert == "alert"):
			alertmessage.value = "WATER DETECTED"
			alertmessage.show()
			alertmessage.cancel(monitor)
			

def check():
	with open("receive.txt") as f1:
		message = f1.read()
		if message == "Connected":
			connectMessage.value = "Connected"	
			monitorButton.show()
			loop = 1
		if message == "Not Connected":
			connectMessage.value = "Not Connected"
			monitorButton.hide()
			loop = 0
			

app = App(bg="white", width="400")

textTitle = Text(app, text="AquaAlert", width="fill", align="top")

checkButton = PushButton(app, text="Check Connection",
					command=check, width="fill", align="top")
					
textdisplay = Text(app, text="Connection:", width="fill", 
					align="top")
					
connectMessage = Text(app, width="fill", align="top")

monitorButton = PushButton(app,text="Start Monitoring", command=monitor, width="fill", align="top")

alertmessage = Text(app, color="red", width="fill", align="top")

resetButton = PushButton(app, text="Click to Reset Alarm, then Restart App", command=resetFiles, width="fill",
						align="top")

app.display()
