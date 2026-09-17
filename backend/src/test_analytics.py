from analytics import start_call, finish_call, get_stats

room = "day8-test-call"

start_call(room)

finish_call(room, "SUCCESS")

print(get_stats())