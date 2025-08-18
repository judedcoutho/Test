import git
import sys
import os

def clone_repo(repo_url, dest_dir=".", branch=None):
    """
    Clone a git repository.
    
    :param repo_url: URL of the git repository
    :param dest_dir: Directory to clone into (default: current folder)
    :param branch: Branch name to clone (default: master)
    """
    # Default to master if no branch provided
    branch = branch if branch else "master"

    repo_name = os.path.basename(repo_url).replace(".git", "")
    clone_path = os.path.join(dest_dir, repo_name)

    if os.path.exists(clone_path):
        print(f"Directory {clone_path} already exists. Aborting.")
        return
    
    print(f"Cloning branch '{branch}' from {repo_url} into {clone_path}...")
    git.Repo.clone_from(repo_url, clone_path, branch=branch)
    print("✅ Clone completed successfully!")

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python clone_repo.py <repo_url> [branch_name]")
        sys.exit(1)

    repo_url = "https://git-codecommit.ap-south-1.amazonaws.com/v1/repos/PXNetworkDiscovery"
    branch = "main"
    
    clone_repo(repo_url, branch=branch)
