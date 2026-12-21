# Aayushya Patel

I train sleep EEG models, work out the aerodynamics of a supersonic RC jet, and fix the open-source EEG tools I use on the way.
Each line below says what I measured and what is still only predicted.

- **Kahlus sleep EEG.** I continued training Meta's released 93.5M-parameter EEG model on public NSRR sleep recordings for 4.70 GPU-hours. Sleep-staging balanced accuracy went from 0.7414 to 0.7555 on HMC, and up 2.35 points on a sealed, preregistered MESA test (343 people, 10 seeds). [Write-up](https://aayushya.net/projects/kahlus)
- **Mach1 CFD, with Jerry Xiao.** Before I trusted SU2 drag numbers, I ran a 5° cone that has an exact answer. The first run read 71% high from a pressure spike at the sharp base corner. After the fix it reads 2.1 to 5.5% low, depending on mesh. CFD-predicted drag area: 0.0074 ± 0.0025 m². Nothing has flown yet. [Project](https://aayushya.net/projects/mach1)
- **Recall.** A local search daemon that puts my files, Gmail, Calendar, Drive, Canvas and Notion in one ChromaDB index, with Raycast, CLI and MCP front ends. Queries take under 200 ms over 1,086 of my own documents on an M-series Mac. [Repo](https://github.com/ptlnextdoor/Recall)
- **braindecode.** 74 merged pull requests to the EEG deep-learning library, including the CareSleepNet sleep stager and the TinyMyo sEMG model. [Pull requests](https://github.com/braindecode/braindecode/pulls?q=is%3Apr+author%3Aptlnextdoor+is%3Amerged)

Reach me through [aayushya.net](https://aayushya.net).
