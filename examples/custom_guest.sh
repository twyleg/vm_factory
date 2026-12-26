#!/bin/bash
set -eu
install -d -o vmuser -g vmuser /home/vmuser/example
printf '%s\n' 'Hello from provisioning' > /home/vmuser/example/hello.txt
chown vmuser:vmuser /home/vmuser/example/hello.txt
