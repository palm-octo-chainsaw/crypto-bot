# Pinned so a republished tag can't invalidate the warm build cache; Dependabot bumps it.
FROM python:3.14-slim@sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f

WORKDIR /app

# requirements.txt, not requirements.in: the direct pins in requirements.in
# leave every transitive dependency free to resolve to whatever is newest at
# build time, so two images built from the same commit could ship different
# libraries. The file compiled from it names all of them.
COPY requirements.txt .

# By default the browser goes into the home of root, where the bot can't read it.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/browsers

# Only the headless shell: the scraper never opens a window, and the full browser
# would add 389 MB that nothing uses.
RUN pip install --no-cache-dir -r requirements.txt && \
    playwright install --with-deps --only-shell chromium && \
    apt-get install -y --no-install-recommends tini && \
    rm -rf /var/lib/apt/lists/* && \
    useradd --create-home bot

COPY . .

# Declared last on purpose. VERSION changes on every release, and Docker
# invalidates the layer it lands on plus everything below it — with these two
# lines at the top, each tag rebuilt the 557 MB pip + chromium layer under a new
# digest, so the k3s node re-pulled all of it and the deploy job outran its
# 180s rollout timeout. Below the heavy layer, a version bump only touches this
# one and the node reuses what it already has.
ARG VERSION=unknown
ENV APP_VERSION=$VERSION

# Chromium leaves its helper processes to PID 1. Python never collects them, which left
# about 480 dead ones a day. tini does, and passes the stop signal on to the bot.
ENTRYPOINT ["tini", "--", "./start.sh"]
CMD ["python", "run.py"]
