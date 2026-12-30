# usertools garage

Small, free tools for people who run more than one AI coding agent.

Borrow anything. Each tool is one Python file with nothing to install. Every one has a demo that needs no account and never touches your files.

| Tool | The question it answers |
|---|---|
| [work split](work-split/) | I have six tasks and three agents. What can they do at the same time? |
| [claim board](claim-board/) | What can my agent work on next without getting in anyone's way? |
| [review combiner](review-combiner/) | Three agents reviewed my change. Can I get one checklist? |
| [list stopper](empty-list-stopper/) | Why did my agent just run the whole test suite? |
| [taking turns](taking-turns/) | Four agents, one computer. Can they run the tests one at a time? |
| [test pair](test-pair/) | Did this test fail before my agent touched it? |

## Try one

Each line makes a new folder, downloads one file and runs its demo.

**work split**

```sh
mkdir work-split && cd ./work-split && curl -fsSLO https://raw.githubusercontent.com/usertools-ai/usertools-garage/main/work-split/work_split.py && python3 work_split.py --demo
```

**claim board**

```sh
mkdir claim-board && cd ./claim-board && curl -fsSLO https://raw.githubusercontent.com/usertools-ai/usertools-garage/main/claim-board/board.py && python3 board.py --demo
```

**review combiner**

```sh
mkdir review-combiner && cd ./review-combiner && curl -fsSLO https://raw.githubusercontent.com/usertools-ai/usertools-garage/main/review-combiner/combine.py && python3 combine.py --demo
```

**list stopper**

```sh
mkdir empty-list-stopper && cd ./empty-list-stopper && curl -fsSLO https://raw.githubusercontent.com/usertools-ai/usertools-garage/main/empty-list-stopper/stop.py && python3 stop.py --demo
```

**taking turns**

```sh
mkdir taking-turns && cd ./taking-turns && curl -fsSLO https://raw.githubusercontent.com/usertools-ai/usertools-garage/main/taking-turns/turns.py && python3 turns.py --demo
```

**test pair**

```sh
mkdir test-pair && cd ./test-pair && curl -fsSLO https://raw.githubusercontent.com/usertools-ai/usertools-garage/main/test-pair/pair.py && python3 pair.py --demo
```

If a line says the folder already exists, delete that folder or change its name in the line, then run it again. A download that failed leaves an empty one behind.

Work split and claim board read the same task list, so you can plan with one and hand out jobs with the other.

## House rules

- One file per tool. Python 3.9 or later on macOS or Linux, standard library only.
- The tools use no AI, no account and no network. List stopper, taking turns and test pair start the commands you give them, and those can do whatever they normally do.
- They never replace one of your files.
- When something in your file is wrong, they say which file and which line.
- They don't promise more than they do. Each README says what its tool can't tell you.

## Ask for a tool

Stuck on something every time you run a few agents? [Open an issue](../../issues) and tell us what happened. The good ones may get built.

Come see the garage: [garage.usertools.ai](https://garage.usertools.ai)

Free, as is, under the license in this repository. The usertools name and pictures aren't part of it.
