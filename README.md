# Pub quiz

Friends add questions by web form, REST API or an AI assistant. You present each round on a screen.

## Install on a VPS

Needs Docker, and a (sub)domain that points to the server.

```sh
echo "HOST_KEY=$(openssl rand -hex 16)" > .env
docker compose up -d --build
cat .env    # the key you log in with
```

The app listens on 127.0.0.1:8000 only, so put your web server with HTTPS in front.

Caddy:

```
quiz.example.org {
    reverse_proxy 127.0.0.1:8000
}
```

nginx, inside the `server` block that has your certificate:

```
client_max_body_size 8m;
location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

## Use

1. Open `/host`, log in with the host key and create a quiz.
2. Send the invite link to the question writers. They see round titles and counts, not each other's questions.
3. Press Present next to a round. Right arrow, space or a click goes on, left arrow goes back, F is full screen. Clickers work.

A round runs: title, questions, all questions once more, swap sheets, then each question followed by its answer.

## Claude, ChatGPT and scripts

- MCP connector: `https://quiz.example.org/mcp`, without authentication. Give the assistant the quiz code. Pictures go through the website or REST API.
- REST: see `/docs`. Writers need only the quiz code. Host calls take `Authorization: Bearer <HOST_KEY>`.

The quiz code is the only protection for adding questions, so close the quiz once you have enough.

## Backup

Everything is in the `quiz-data` volume: `docker compose cp quiz:/data ./backup`
