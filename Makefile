# Agents Platform — dev convenience (run from the Mac).
# Set your VPS once:  export VPS=administrator@YOUR.VPS.IP
VPS ?= administrator@CHANGE.ME
REMOTE ?= C:\\agents

.PHONY: list run deploy logs status

list:            ## list registered agents
	python3 -m platform.run_agent --list

run:             ## run one agent locally (make run A=demo)
	python3 -m platform.run_agent $(A)

deploy:          ## push + deploy to the VPS
	git push
	pwsh ./deploy/deploy.ps1 -VpsHost $(VPS) -RemotePath "$(REMOTE)"

logs:            ## tail the platform log on the VPS
	ssh $(VPS) "powershell -Command \"Get-Content $(REMOTE)\\logs\\platform.log -Tail 50\""

status:          ## show service status on the VPS
	ssh $(VPS) "powershell -Command \"Get-Service agents-* | Format-Table -AutoSize\""
