#!/bin/bash

# Reformed test cases

failed=0
mkdir -p flow_results

# Reap only the server started by this test.
stop_server() {
    if [ -n "$server_pid" ]; then
        kill -KILL "$server_pid" 2>/dev/null
        wait "$server_pid" 2>/dev/null
        server_pid=""
    fi
}
server_pid=""
trap stop_server EXIT
if nc -z localhost 4000; then
    echo "Port 4000 is already in use" >&2
    exit 1
fi

###############################################
# Test 1: Test if HTTP server can start
###############################################
echo "Test 1 started"

./test_httpd_t1 &
server_pid=$!

sleep 3

if ps -p $server_pid > /dev/null; then
    echo "Test 1 passed"
    echo "Server PID: $server_pid" > flow_results/test1_success.log
else
    echo "Test 1 failed" >&2
    echo "Failed to start server" > flow_results/test1_fail.log
    failed=1
fi

# Kill server for this testcase
stop_server
echo "Test 1 ended"

###############################################
# Test 2: Test sending HTTP request with curl
###############################################
echo "Test 2 started"

./test_httpd_t2 &
server_pid=$!
sleep 3

response=$(curl --noproxy "*" --max-time 5 -s --connect-timeout 5 http://localhost:4000/)
if kill -0 "$server_pid" 2>/dev/null && [[ $response == *"Welcome to J. David's webserver"* ]]; then
    echo "Test 2 passed"
    echo "$response" > flow_results/test2_success.log
else
    echo "Test 2 failed" >&2
    echo "Response: $response" > flow_results/test2_fail.log
    failed=1
fi

stop_server
echo "Test 2 ended"

###############################################
# Test 3: Test client communication with server
###############################################
echo "Test 3 started"

./test_httpd_t3 &
server_pid=$!
sleep 3

if [ ! -f "./test_client_t3" ] || ! kill -0 "$server_pid" 2>/dev/null; then
    echo "Test 3 failed" >&2
    echo "Client executable not found" > flow_results/test3_fail.log
    failed=1
else
    client_output=$(timeout 10 ./test_client_t3 2>&1)
    client_exit_code=$?

    if [ $client_exit_code -eq 0 ]; then
        if [[ $client_output == *"char from server = H"* ]]; then
            echo "Test 3 passed"
            echo "$client_output" > flow_results/test3_success.log
        else
            echo "Test 3 failed" >&2
            echo "Actual: $client_output" > flow_results/test3_fail.log
            failed=1
        fi
    else
        echo "Test 3 failed" >&2
        echo "Client output: $client_output" > flow_results/test3_fail.log
        failed=1
    fi
fi

stop_server
echo "Test 3 ended"

exit $failed
