# potato

## Run with Docker

Build the Docker image:

```sh
docker build -t potato .
```

Start the container:

```sh
docker run --name potato -p 5000:5000 potato
```

Then open http://localhost:5000.
