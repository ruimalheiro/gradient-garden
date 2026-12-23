# Distributed training

[Gradient Garden](../README.md) - [Setup](../README.md#setup) - [Data preparation](data_preparation.md) - [Recipes and training](training.md)

[Single node](#single-node) - [Static rendezvous](#static-rendezvous) - [c10d rendezvous](#c10d-rendezvous) - [Network configuration](#network-configuration) - [Troubleshooting](#troubleshooting) - [Resume](#resume-a-distributed-run)

The recipe selects the training strategy. `torchrun` launches the workers and tells them where to meet. Gradient Garden reads `RANK`, `LOCAL_RANK` and `WORLD_SIZE` from the launcher and initializes NCCL on CUDA. CPU debugging runs in a single process.

## Before launching

1. Use the same code revision, Python environment and recipe on every node. Run the commands from the repository root with the environment activated. The [debug recipe](../recipes/pretraining/debug.yaml) uses BF16, so check GPU support on each node.
2. Prepare the data once. If the nodes share storage, run the command below on one node and wait for it to finish. Otherwise, copy the prepared data, including the evaluation files, to the configured paths on every node.
3. Make any input checkpoint and model assets accessible to every worker. Check that the output directory is writable by the node hosting rank 0.
4. For multiple nodes, select a host reachable by all nodes and a free port for the job. Use the same endpoint on every node. The nodes also need to communicate directly for NCCL.

```bash
RECIPE=recipes/pretraining/debug.yaml
python prepare_datasets.py --recipe "$RECIPE"
```

For the debug recipe, each node needs the entire
`datasets/debug/pretraining/` directory, including the hidden
`.prep_state/` directory, and the three benchmark directories under
`datasets/debug/evals/`. Run the launch command once per node.
Each launcher starts one worker per GPU.

## Choose DDP or FSDP2

| Strategy | Recipe settings under `config.runtime` | What each GPU holds |
| --- | --- | --- |
| DistributedDataParallel (DDP) | `use_fsdp: false` | A model replica with its gradients and optimizer state |
| Fully Sharded Data Parallel (FSDP2) | `use_fsdp: true` and `use_torch_compile: false` | Shards of model parameters, gradients and optimizer state between computations |

The debug recipe uses DDP under `torchrun`. To try FSDP2, make a local copy of the recipe, set both options above and point `RECIPE` at that file on all nodes. The [trainer](../engine/trainer.py) requires an initialized process group for FSDP2 and rejects `use_torch_compile: true` in this mode. Both strategies use the launch commands below.

## Check batch size

Use `--micro-batch-size` to adjust memory use. The total batch size in tokens must be divisible by `micro_batch_size x max_seq_len x world_size`.

For the pretraining debug recipe, each GPU processes two sequences of 1024 tokens per microbatch. The target is 32768 tokens per optimizer update. Multiply the number of nodes by the GPUs per node to get the world size, then divide the target by the tokens processed in one microbatch across all GPUs.

| Nodes | GPUs per node | World size | Tokens per microbatch across all GPUs | Accumulation steps |
| --- | --- | --- | --- | --- |
| 1 | 1 | 1 | 2048 | 16 |
| 1 | 4 | 4 | 8192 | 4 |
| 2 | 4 | 8 | 16384 | 2 |
| 2 | 8 | 16 | 32768 | 1 |

## Single node

This launches four workers on one machine. Set `GPUS_PER_NODE` to the number of visible GPUs you want to use.

```bash
RECIPE=recipes/pretraining/debug.yaml
GPUS_PER_NODE=4
torchrun --standalone --nproc-per-node="$GPUS_PER_NODE" train.py --recipe "$RECIPE"
```

## Static rendezvous

Use this when you know the node assignments in advance. The example uses two machines with four GPUs each. Replace `10.0.0.10` with the reachable address of node 0 on both machines. Change the port on both if 29500 is in use.

**Node 0**

```bash
RECIPE=recipes/pretraining/debug.yaml
NNODES=2
GPUS_PER_NODE=4
NODE_RANK=0
MASTER_ADDR=10.0.0.10
MASTER_PORT=29500

torchrun --nnodes="$NNODES" --nproc-per-node="$GPUS_PER_NODE" \
  --node-rank="$NODE_RANK" --master-addr="$MASTER_ADDR" --master-port="$MASTER_PORT" \
  train.py --recipe "$RECIPE"
```

**Node 1**

```bash
RECIPE=recipes/pretraining/debug.yaml
NNODES=2
GPUS_PER_NODE=4
NODE_RANK=1
MASTER_ADDR=10.0.0.10
MASTER_PORT=29500

torchrun --nnodes="$NNODES" --nproc-per-node="$GPUS_PER_NODE" \
  --node-rank="$NODE_RANK" --master-addr="$MASTER_ADDR" --master-port="$MASTER_PORT" \
  train.py --recipe "$RECIPE"
```

Only `NODE_RANK` changes between these commands. For a larger job, use one distinct node rank from 0 through `NNODES - 1` on each machine. Do not set the worker ranks yourself.

## c10d rendezvous

Use this alternative to run the same command on every node. Set the endpoint to a reachable host and port on one of the participating nodes. Choose a unique job ID and share it across all nodes in the job. This example has a fixed size of two nodes.

```bash
RECIPE=recipes/pretraining/debug.yaml
NNODES=2
GPUS_PER_NODE=4
RDZV_EP=10.0.0.10:29500
RDZV_ID=gradient-garden-debug-001

torchrun --nnodes="$NNODES" --nproc-per-node="$GPUS_PER_NODE" \
  --rdzv-backend=c10d --rdzv-endpoint="$RDZV_EP" --rdzv-id="$RDZV_ID" \
  train.py --recipe "$RECIPE"
```

With c10d, the rendezvous assigns ranks. Omit `--node-rank`. A fixed `--nnodes=2` means both nodes must join. For background, see the [PyTorch multi-node tutorial](https://docs.pytorch.org/tutorials/intermediate/ddp_series_multinode.html).

## Network configuration

Start with the cluster defaults. Apply optional settings in the shell that launches each node. Use a fresh shell when switching between network configurations so an old override cannot affect the next run.

**Runtime settings**

```bash
export OMP_NUM_THREADS=1
export PYTHONUNBUFFERED=1
export NCCL_DEBUG=WARN
```

One OpenMP thread per process is a starting point when many workers share a CPU. Unbuffered output makes messages visible sooner. The [distributed runtime](../engine/distributed.py) sets `TORCH_NCCL_ASYNC_ERROR_HANDLING` to `1` unless the environment already defines it.

**Choosing a socket interface**

NCCL normally chooses an interface automatically. On Linux, inspect the route to a peer if a node has several network interfaces. Replace the example address with the *other* node's address. Checking a route to the local machine can return the loopback interface.

```bash
PEER_ADDR=10.0.0.11
ip -o route get "$PEER_ADDR"
```

If the route uses `eth0` and that is the intended interface, the following selects that exact name. Use the appropriate name on each machine. An explicit selection overrides NCCL's automatic choice.

```bash
export NCCL_SOCKET_IFNAME='=eth0'
```

**Ethernet with TCP sockets**

To test a socket-only path, disable the InfiniBand and RoCE transport for this run. Leave it enabled if your Ethernet cluster uses RoCE.

```bash
export NCCL_IB_DISABLE=1
```

On a fast socket network, you can benchmark these optional settings against the defaults. More helper threads can consume additional CPU time.

```bash
export NCCL_SOCKET_NTHREADS=4
export NCCL_NSOCKS_PERTHREAD=8
```

**InfiniBand or RoCE**

On Linux, inspect the adapters visible to the job. Allow NCCL to use the RDMA transport.

```bash
ls /sys/class/infiniband
export NCCL_IB_DISABLE=0
```

If the cluster requires specific adapters, select only the ones assigned to the job. The following example uses port 1 on each of two adapters. Replace both names and port numbers with the ones for that node.

```bash
export NCCL_IB_HCA='=mlx5_0:1,mlx5_1:1'
```

`NCCL_IB_HCA` selects RDMA adapters. `NCCL_SOCKET_IFNAME` selects IP interfaces. See NVIDIA's [NCCL environment variables](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/env.html) for the details of each option.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Waiting for workers to join | Start a launcher on every node. Compare the endpoint and node count. Check distinct ranks for static launches or a shared job ID for c10d. |
| Workers join but the first collective stalls | Check peer connectivity and the selected interfaces. Temporarily set `NCCL_DEBUG=INFO` before launching to see transport choices. |
| A worker cannot find a file | Check the working directory and the configured paths on that machine, including scheduled benchmarks and any input checkpoint. |
| Invalid device ordinal | Compare `--nproc-per-node` with the GPUs visible to the job on each node. |
| Batch size divisibility error | Recalculate the [accumulation steps](#check-batch-size) with the full world size. |
| Out of memory | Reduce the microbatch size on every node and recheck divisibility. Consider FSDP2 if the model or optimizer state is the limiting factor. |

For the two-node examples, look for `DDP world size: 8` in the trainer log. Verify that training advances and the first checkpoint appears under the run directory before committing to a longer run.

## Resume a distributed run

To [resume training](training.md#resume-training), append `--checkpoint` and the same checkpoint path after the recipe argument on every node. Check that all workers can read it. Keep the original world size to restore the saved data loader positions. When world size changes, the trainer discards those positions even if the stage is unchanged.
