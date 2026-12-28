# Pub quiz

Friends add questions by web form, REST API or an AI assistant, each with a personal link you send them. You present each round on a screen.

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

## Run locally

```sh
HOST_KEY=localtestkey123 uv run uvicorn app:app --reload
```

Open http://localhost:8000/host. Data goes in `./data/`.

## Use

1. Open `/host`, log in with the host key and create a quiz.
2. Add each writer by name and send them their personal link. With it they make their own rounds and questions, on any device, and can present their rounds to try them out. They never see anyone else's rounds. You see everything and decide the order of the rounds.
3. Press Present next to a round. Right arrow, space or a click goes on, left arrow goes back, F is full screen. Clickers work.

A round runs: title, questions, all questions once more, swap sheets, then each question followed by its answer.

Questions can have a Spotify song link, with optional times to play from and to. The clip plays on the question slide. P plays or pauses, R replays the clip from its start, O plays on past its end. The Spotify player, with title and cover, appears only on the answer. For whole songs rather than 30-second previews, log into open.spotify.com in the presenting browser (Chrome works best).

## Claude, ChatGPT and scripts

- MCP connector: `https://quiz.example.org/mcp`, without authentication. Writers give the assistant their personal link. Pictures go through the website or REST API.
- REST: see `/docs`. Writers use the token from their link (`/w/<token>`). Host calls take `Authorization: Bearer <HOST_KEY>`.

A writer's link is all they need, so treat it like a password. If one leaks, make a new link for that writer on the host page; the old one stops working at once.

## Backup

Everything is in the `quiz-data` volume: `docker compose cp quiz:/data ./backup`
