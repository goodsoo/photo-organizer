-- ~/Applications/사진정리.app 원본. 만들기: bin/make-app.sh
-- main 에 합친 뒤엔 projects/photo-organizer, 그 전엔 밤 작업 워크트리의 실행기를 쓴다.
set base to (POSIX path of (path to home folder)) & "Library/Mobile Documents/com~apple~CloudDocs/projects/photo-organizer"
set candidates to {base & "/bin/launch.sh", base & "/.claude/worktrees/night-2026-12-29/bin/launch.sh"}
repeat with p in candidates
	try
		do shell script "test -x " & quoted form of (p as text)
		do shell script "/bin/bash " & quoted form of (p as text) & " >/dev/null 2>&1 &"
		return
	end try
end repeat
display alert "사진정리" message "앱 폴더를 찾지 못했어요: " & base as warning
